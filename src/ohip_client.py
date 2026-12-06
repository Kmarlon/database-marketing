from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import date
from typing import Any, AsyncIterator, Optional

import httpx

from src.config import Settings

logger = logging.getLogger("carmel_etl.ohip")


class OHIPClientError(RuntimeError):
    """Erro irrecuperável retornado pela API OHIP."""


class OHIPClient:
    """
    Cliente HTTP assíncrono para o Oracle Hospitality Integration Platform (OHIP).
    Implementa:
      - OAuth 2.0 automático (OCIM client_credentials ou SSD password) com renovação antecipada
      - Semáforo de concorrência e espaçamento mínimo entre chamadas (proteção da base de produção)
      - Retry exponencial com jitter para HTTP 429 (respeitando Retry-After) e erros 5xx/rede
      - Paginação REST (limit/offset/hasMore) para rsv/v1, crm/v1 e csh/v1
      - Fluxo Async API (rsvAsync/v1: POST -> HEAD polling -> GET) quando habilitado por resort
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.base_url = settings.ohip_gateway_url.rstrip("/")
        self._semaphore = asyncio.Semaphore(max(1, settings.ohip_max_concurrency))
        self._token_lock = asyncio.Lock()
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._min_interval_sec = max(0.0, settings.ohip_min_interval_ms / 1000.0)
        self._client: Optional[httpx.AsyncClient] = None
        self._folio_working_instructions: Optional[list[str]] = None
        self._folio_history_enabled: Optional[bool] = None
        self._check_details_enabled: Optional[bool] = None

    async def __aenter__(self) -> "OHIPClient":
        timeout = httpx.Timeout(self.settings.ohip_request_timeout_sec, connect=15.0)
        limits = httpx.Limits(
            max_connections=max(5, self.settings.ohip_max_concurrency * 2),
            max_keepalive_connections=self.settings.ohip_max_concurrency,
        )
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            limits=limits,
        )
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -------------------------------------------------------------------------
    # Autenticação OAuth 2.0 OHIP
    # -------------------------------------------------------------------------
    async def _ensure_token(self) -> str:
        now = time.monotonic()
        if self._access_token and now < (self._token_expires_at - 60):
            return self._access_token

        async with self._token_lock:
            now = time.monotonic()
            if self._access_token and now < (self._token_expires_at - 60):
                return self._access_token

            assert self._client is not None, "OHIPClient deve ser usado como async context manager"
            if not self.settings.ohip_client_id or not self.settings.ohip_app_key:
                raise OHIPClientError(
                    "Credenciais OHIP ausentes (OHIP_CLIENT_ID / OHIP_CLIENT_SECRET / OHIP_APP_KEY)."
                )

            headers: dict[str, str] = {
                "x-app-key": self.settings.ohip_app_key,
                "Accept": "application/json",
            }
            if self.settings.ohip_enterprise_id:
                headers["enterpriseId"] = self.settings.ohip_enterprise_id

            form_data: dict[str, str] = {
                "grant_type": self.settings.ohip_grant_type,
            }
            if self.settings.ohip_auth_scope:
                form_data["scope"] = self.settings.ohip_auth_scope

            if self.settings.ohip_grant_type == "password":
                form_data["username"] = self.settings.ohip_username or ""
                form_data["password"] = self.settings.ohip_password or ""

            logger.info("Solicitando novo access_token OAuth2 no OHIP...")
            resp = await self._client.post(
                "/oauth/v1/tokens",
                data=form_data,
                headers=headers,
                auth=(self.settings.ohip_client_id, self.settings.ohip_client_secret),
            )
            if resp.status_code >= 400:
                raise OHIPClientError(
                    f"Falha ao autenticar no OHIP (HTTP {resp.status_code}): {resp.text[:500]}"
                )

            token_data = resp.json()
            self._access_token = token_data["access_token"]
            expires_in = int(token_data.get("expires_in", 3600))
            self._token_expires_at = time.monotonic() + expires_in
            logger.info("Token OAuth2 obtido com sucesso (expira em %ss).", expires_in)
            return self._access_token

    # -------------------------------------------------------------------------
    # Requisição Resiliente com Rate-Limit e Backoff
    # -------------------------------------------------------------------------
    async def request(
        self,
        method: str,
        path: str,
        *,
        hotel_id: Optional[str] = None,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        allow_404: bool = False,
    ) -> httpx.Response:
        assert self._client is not None, "OHIPClient não inicializado"

        max_retries = self.settings.ohip_max_retries
        for attempt in range(1, max_retries + 2):
            token = await self._ensure_token()
            headers: dict[str, str] = {
                "Authorization": f"Bearer {token}",
                "x-app-key": self.settings.ohip_app_key,
                "Accept": "application/json",
            }
            if hotel_id:
                headers["x-hotelid"] = hotel_id

            async with self._semaphore:
                if self._min_interval_sec > 0:
                    await asyncio.sleep(self._min_interval_sec)

                try:
                    resp = await self._client.request(
                        method=method,
                        url=path,
                        params=params,
                        json=json_body,
                        headers=headers,
                    )
                except (httpx.TransportError, httpx.TimeoutException) as exc:
                    if attempt > max_retries:
                        raise OHIPClientError(
                            f"Erro de transporte OHIP em {method} {path} após {max_retries} tentativas: {exc}"
                        ) from exc
                    wait_s = min(30.0, (2 ** (attempt - 1)) + random.uniform(0.2, 1.0))
                    logger.warning(
                        "Timeout/rede em %s %s (tentativa %d/%d). Aguardando %.1fs...",
                        method,
                        path,
                        attempt,
                        max_retries,
                        wait_s,
                    )
                    await asyncio.sleep(wait_s)
                    continue

            if resp.status_code == 401 and attempt <= max_retries:
                logger.warning("Token expirado/401 em %s %s; forçando renovação...", method, path)
                self._access_token = None
                continue

            if resp.status_code == 404 and allow_404:
                return resp

            if resp.status_code == 204:
                return resp

            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt > max_retries:
                    raise OHIPClientError(
                        f"OHIP indisponível/rate-limited em {method} {path} "
                        f"(HTTP {resp.status_code}): {resp.text[:400]}"
                    )
                retry_after = resp.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    wait_s = float(retry_after) + random.uniform(0.2, 0.8)
                else:
                    wait_s = min(60.0, (2 ** attempt) + random.uniform(0.3, 1.5))
                logger.warning(
                    "HTTP %d em %s %s (resort=%s, tentativa %d/%d). Backoff %.1fs...",
                    resp.status_code,
                    method,
                    path,
                    hotel_id or "-",
                    attempt,
                    max_retries,
                    wait_s,
                )
                await asyncio.sleep(wait_s)
                continue

            if resp.status_code >= 400:
                raise OHIPClientError(
                    f"Erro HTTP {resp.status_code} em {method} {path} "
                    f"(resort={hotel_id}): {resp.text[:600]}"
                )

            return resp

        raise OHIPClientError(f"Limite de tentativas excedido para {method} {path}")

    # -------------------------------------------------------------------------
    # Reservas — Paginação REST (rsv/v1)
    # -------------------------------------------------------------------------
    async def iter_reservations_window(
        self,
        hotel_id: str,
        *,
        start_date: date,
        end_date: date,
        search_type: str = "arrival",
    ) -> AsyncIterator[dict[str, Any]]:
        """
        Itera sobre reservas do resort em janela de datas via GET /rsv/v1/hotels/{hotelId}/reservations.
        Nota: na OHIP RSV v1 da rede Carmel, `offset` é o índice de página (0, 1, 2...).
        """
        limit = self.settings.ohip_page_limit
        max_pages = 50
        seen_keys: set[str] = set()

        for page in range(max_pages):
            params: dict[str, Any] = {
                "limit": limit,
                "offset": page,
                "fetchInstructions": ["Reservation", "RevenuesAndBalances"],
            }
            if search_type == "arrival":
                params["arrivalStartDate"] = start_date.isoformat()
                params["arrivalEndDate"] = end_date.isoformat()
            elif search_type == "departure":
                params["departureStartDate"] = start_date.isoformat()
                params["departureEndDate"] = end_date.isoformat()
            elif search_type == "created":
                params["createdOnStartDate"] = start_date.isoformat()
                params["createdOnEndDate"] = end_date.isoformat()
            else:
                raise ValueError(f"search_type inválido: {search_type}")

            resp = await self.request(
                "GET",
                f"/rsv/v1/hotels/{hotel_id}/reservations",
                hotel_id=hotel_id,
                params=params,
                allow_404=True,
            )
            if resp.status_code in (204, 404) or not resp.content:
                break

            payload = resp.json()
            reservations_block = payload.get("reservations", payload)
            items: list[dict[str, Any]] = (
                reservations_block.get("reservationInfo")
                or reservations_block.get("reservation")
                or []
            )
            if not items:
                break

            new_in_page = 0
            for item in items:
                id_list = item.get("reservationIdList") or []
                key = str(id_list[0].get("id")) if isinstance(id_list, list) and id_list and isinstance(id_list[0], dict) else str(id(item))
                if key not in seen_keys:
                    seen_keys.add(key)
                    new_in_page += 1
                    yield item

            has_more = bool(
                reservations_block.get("hasMore")
                or payload.get("hasMore")
            )
            if not has_more or new_in_page == 0:
                break

    async def get_reservation_detail(
        self, hotel_id: str, resv_name_id: int | str
    ) -> Optional[dict[str, Any]]:
        """Busca detalhes completos da reserva (usa fetchInstructions homologados na OHIP)."""
        resp = await self.request(
            "GET",
            f"/rsv/v1/hotels/{hotel_id}/reservations/{resv_name_id}",
            hotel_id=hotel_id,
            params={
                "fetchInstructions": ["Reservation", "RevenuesAndBalances"],
            },
            allow_404=True,
        )
        if resp.status_code in (204, 404) or not resp.content:
            return None
        data = resp.json()
        resv_list = data.get("reservations", {}).get("reservation", [])
        if isinstance(resv_list, list) and resv_list:
            return resv_list[0]
        return data

    # -------------------------------------------------------------------------
    # Reservas — Async Bulk API (rsvAsync/v1) quando habilitada no resort
    # -------------------------------------------------------------------------
    async def fetch_reservations_async_bulk(
        self,
        hotel_id: str,
        *,
        start_date: date,
        end_date: date,
        poll_interval_sec: float = 5.0,
        max_Wait_sec: float = 300.0,
    ) -> list[dict[str, Any]]:
        """
        Executa extração assíncrona OHIP (POST -> HEAD 202/201 -> GET) em /rsvAsync/v1.
        Caso o módulo rsvAsync não esteja habilitado para o tenant, faz fallback transparente
        para iter_reservations_window.
        """
        body = {
            "criteria": {
                "hotelId": hotel_id,
                "arrivalStartDate": start_date.isoformat(),
                "arrivalEndDate": end_date.isoformat(),
            }
        }
        try:
            start_resp = await self.request(
                "POST",
                f"/rsvAsync/v1/hotels/{hotel_id}/reservations",
                hotel_id=hotel_id,
                json_body=body,
            )
        except OHIPClientError as exc:
            logger.warning(
                "rsvAsync indisponível para %s (%s). Usando fallback REST paginado.",
                hotel_id,
                exc,
            )
            return [
                r
                async for r in self.iter_reservations_window(
                    hotel_id, start_date=start_date, end_date=end_date, search_type="arrival"
                )
            ]

        location = start_resp.headers.get("Location") or ""
        external_id = location.rstrip("/").split("/")[-1] if location else None
        if not external_id:
            data = start_resp.json() if start_resp.content else {}
            external_id = data.get("id") or data.get("processId")

        if not external_id:
            raise OHIPClientError(f"rsvAsync não retornou identificador de processo para {hotel_id}")

        status_path = f"/rsvAsync/v1/hotels/{hotel_id}/reservations/{external_id}"
        deadline = time.monotonic() + max_Wait_sec
        while time.monotonic() < deadline:
            head_resp = await self.request("HEAD", status_path, hotel_id=hotel_id)
            if head_resp.status_code in (200, 201):
                get_resp = await self.request("GET", status_path, hotel_id=hotel_id)
                payload = get_resp.json() if get_resp.content else {}
                return (
                    payload.get("reservations", {}).get("reservationInfo")
                    or payload.get("reservations", {}).get("reservation")
                    or []
                )
            await asyncio.sleep(poll_interval_sec)

        raise OHIPClientError(f"Timeout aguardando job rsvAsync {external_id} no resort {hotel_id}")

    # -------------------------------------------------------------------------
    # Perfis de Hóspedes (crm/v1)
    # -------------------------------------------------------------------------
    async def get_profile(
        self, profile_id: str, hotel_id: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        """Consulta ficha completa do perfil no OPERA Cloud CRM."""
        resp = await self.request(
            "GET",
            f"/crm/v1/profiles/{profile_id}",
            hotel_id=hotel_id,
            params={
                "fetchInstructions": ["Profile", "Communication", "Address"],
            },
            allow_404=True,
        )
        if resp.status_code in (204, 404) or not resp.content:
            return None
        return resp.json()

    # -------------------------------------------------------------------------
    # Fólios e Transações de Consumo (csh/v1)
    # -------------------------------------------------------------------------
    async def _fetch_folio_raw(
        self,
        hotel_id: str,
        resv_name_id: int | str,
        *,
        folio_window_no: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        path = f"/csh/v1/hotels/{hotel_id}/reservations/{resv_name_id}/folios"
        base_extra: dict[str, Any] = {
            "includeFolioHistory": "true",
            "limit": 200,
        }
        if folio_window_no is not None:
            base_extra["folioWindowNo"] = folio_window_no

        if self._folio_working_instructions is not None:
            instruction_candidates = [self._folio_working_instructions]
        else:
            instruction_candidates = [
                ["Postings", "Transactioncodes", "Windowbalances", "Totalbalance"],
                ["Folio", "Postings", "Transactioncodes"],
                ["Postings", "Transactioncodes"],
                ["Postings"],
            ]

        resp = None
        last_exc: Optional[Exception] = None
        for instructions in instruction_candidates:
            try:
                resp = await self.request(
                    "GET",
                    path,
                    hotel_id=hotel_id,
                    params={**base_extra, "fetchInstructions": instructions},
                    allow_404=True,
                )
                self._folio_working_instructions = instructions
                break
            except OHIPClientError as exc:
                last_exc = exc
                continue

        if resp is None:
            if last_exc:
                raise last_exc
            return None
        if resp.status_code in (204, 404) or not resp.content:
            return None
        return resp.json()

    async def get_folio_history(
        self, hotel_id: str, resv_name_id: int | str
    ) -> Optional[dict[str, Any]]:
        """Consulta histórico de fólios fechados (reservas Checked Out) em /csh/v1/hotels/{hotelId}/folioHistory."""
        if self._folio_history_enabled is False:
            return None

        path = f"/csh/v1/hotels/{hotel_id}/folioHistory"
        try:
            resp = await self.request(
                "GET",
                path,
                hotel_id=hotel_id,
                params={
                    "reservationId": str(resv_name_id),
                    "checkOut": "true",
                },
                allow_404=True,
            )
            self._folio_history_enabled = True
            if resp.status_code in (204, 404) or not resp.content:
                return None
            return resp.json()
        except OHIPClientError as exc:
            if "HTTP 400" in str(exc) or "HTTP 403" in str(exc):
                logger.warning("Endpoint /folioHistory indisponível neste tenant OHIP (%s); desabilitando fallback.", exc)
                self._folio_history_enabled = False
            return None

    async def get_reservation_folios(
        self, hotel_id: str, resv_name_id: int | str
    ) -> Optional[dict[str, Any]]:
        """
        Consulta fólios e lançamentos (postings) de uma reserva:
          1. Consulta multi-janela com fetchInstructions=['Folio', 'Postings', 'Transactioncodes'].
          2. Se houver janelas com emptyWindow=false mas sem blocos `postings` no retorno principal,
             consulta cada janela individualmente (?folioWindowNo=N).
        """
        main_payload = await self._fetch_folio_raw(hotel_id, resv_name_id)
        if not main_payload:
            return None

        # Verifica rapidamente se o payload principal já trouxe blocos `folios`/`postings`
        folio_info = main_payload.get("reservationFolioInformation") or {}
        windows = folio_info.get("folioWindows") or []
        has_inline_postings = any(
            isinstance(w, dict) and (w.get("folios") or w.get("postings"))
            for w in (windows if isinstance(windows, list) else [])
        )

        if not has_inline_postings and isinstance(windows, list):
            extra_windows: list[dict[str, Any]] = []
            for win in windows:
                if not isinstance(win, dict):
                    continue
                if win.get("emptyWindow") is False:
                    win_no = win.get("folioWindowNo")
                    if win_no is not None:
                        try:
                            win_payload = await self._fetch_folio_raw(
                                hotel_id, resv_name_id, folio_window_no=int(win_no)
                            )
                            if win_payload:
                                extra_windows.append(win_payload)
                        except OHIPClientError:
                            continue
            if extra_windows:
                main_payload["_targetedWindows"] = extra_windows

        return main_payload

    async def get_check_details(
        self, hotel_id: str, check_no: str
    ) -> Optional[dict[str, Any]]:
        """
        Consulta o detalhe da comanda/check do Simphony POS gravado no OPERA Cloud:
        GET /csh/v1/hotels/{hotelId}/check/{checkNo}
        """
        if self._check_details_enabled is False:
            return None

        path = f"/csh/v1/hotels/{hotel_id}/check/{check_no}"
        try:
            resp = await self.request(
                "GET",
                path,
                hotel_id=hotel_id,
                allow_404=True,
            )
            self._check_details_enabled = True
            if resp.status_code in (204, 404) or not resp.content:
                return None
            return resp.json()
        except OHIPClientError as exc:
            if "HTTP 403" in str(exc) or "HTTP 405" in str(exc):
                logger.warning(
                    "Endpoint GET /csh/v1/hotels/{hotelId}/check/{checkNo} indisponível (%s); desabilitando nesta execução.",
                    exc,
                )
                self._check_details_enabled = False
            return None
