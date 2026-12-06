from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from src.config import Settings
from src.db import DatabaseRepository
from src.ohip_client import OHIPClient
from src.parsers import (
    parse_check_details,
    parse_folio_postings,
    parse_profile,
    parse_reservation,
)

logger = logging.getLogger("carmel_etl.pipeline")

FOLIO_ELIGIBLE_STATUSES = {
    "CHECKED OUT",
    "CHECKED IN",
    "IN HOUSE",
    "DUE OUT",
}


def _to_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _collect_all_keys(obj: Any, out: set[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.add(str(k))
            _collect_all_keys(v, out)
    elif isinstance(obj, list):
        for item in obj[:5]:
            _collect_all_keys(item, out)


def touch_heartbeat(settings: Settings) -> None:
    try:
        settings.heartbeat_file.parent.mkdir(parents=True, exist_ok=True)
        settings.heartbeat_file.write_text(
            datetime.now(timezone.utc).isoformat(), encoding="utf-8"
        )
    except OSError:
        pass


def iter_date_chunks(start_date: date, end_date: date, chunk_days: int) -> list[tuple[date, date]]:
    chunks: list[tuple[date, date]] = []
    cursor = start_date
    step = max(1, chunk_days)
    while cursor <= end_date:
        chunk_end = min(end_date, cursor + timedelta(days=step - 1))
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(days=1)
    return chunks


class CarmelETLPipeline:
    """
    Orquestrador ponta a ponta:
      1. Extrai reservas do OHIP (REST paginado ou rsvAsync) sem sobrecarregar produção
      2. Enriquece apenas reservas novas/alteradas com detalhes/pacotes, perfis (CPF) e fólios (consumo)
      3. Persiste dados brutos em crm_staging (JSONB auditável)
      4. Executa transformação SQL idempotente alimentando dim_hospede_cpf, fato_reserva_consumo e views
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.repo = DatabaseRepository(settings)
        self._last_folio_diagnostic: Optional[dict[str, Any]] = None

    async def _process_reservations_batch(
        self,
        ohip: OHIPClient,
        resort_code: str,
        raw_summaries: list[dict[str, Any]],
    ) -> tuple[int, int, int]:
        """Processa um lote de resumos de reserva de um resort e retorna contagens (resv, perfis, trx)."""
        if not raw_summaries:
            return 0, 0, 0

        # 1. Pré-parse dos resumos para identificar IDs, descartar Posting Master (PM) e detectar deltas
        excluded_types = self.settings.excluded_room_types_set
        preliminary: list[tuple[dict[str, Any], dict[str, Any]]] = []
        skipped_pseudo = 0
        for raw in raw_summaries:
            parsed = parse_reservation(
                resort_code, raw, excluded_room_types=excluded_types
            )
            if parsed is None:
                continue
            if parsed.get("is_pseudo_room"):
                skipped_pseudo += 1
                continue
            preliminary.append((raw, parsed))

        if skipped_pseudo:
            logger.info(
                "[%s] %d reserva(s) Posting Master / pseudo quarto (%s) ignoradas na extração.",
                resort_code,
                skipped_pseudo,
                ",".join(sorted(excluded_types)),
            )

        if not preliminary:
            return 0, 0, 0

        # Deduplica por resv_name_id dentro do próprio lote
        dedup_map: dict[int, tuple[dict[str, Any], dict[str, Any]]] = {}
        for raw, parsed in preliminary:
            dedup_map[parsed["resv_name_id"]] = (raw, parsed)

        existing_ts = self.repo.get_existing_reservation_timestamps(
            resort_code, list(dedup_map.keys())
        )
        existing_folios = self.repo.get_reservations_with_folios(
            resort_code, list(dedup_map.keys())
        )

        # Determina quais reservas mudaram, não existem em staging ou ainda estão sem lançamentos de fólio
        to_enrich: list[tuple[dict[str, Any], dict[str, Any]]] = []
        unchanged_rows: list[dict[str, Any]] = []

        for resv_id, (raw, parsed) in dedup_map.items():
            prev_ts = _to_utc(existing_ts.get(resv_id))
            curr_ts = _to_utc(parsed.get("last_modify_ts"))
            needs_folio = (
                self.settings.ohip_fetch_folios
                and parsed.get("status_reserva") in FOLIO_ELIGIBLE_STATUSES
                and resv_id not in existing_folios
            )
            if (
                resv_id in existing_ts
                and prev_ts
                and curr_ts
                and curr_ts <= prev_ts
                and not needs_folio
            ):
                unchanged_rows.append(parsed)
            else:
                to_enrich.append((raw, parsed))

        logger.info(
            "[%s] Reservas únicas na janela: %d (%d novas/alteradas para enriquecimento, %d inalteradas).",
            resort_code,
            len(dedup_map),
            len(to_enrich),
            len(unchanged_rows),
        )

        # 2. Enriquecimento concorrente controlado (Detalhes + Pacotes + Fólios)
        enriched_reservations: list[dict[str, Any]] = list(unchanged_rows)
        all_transactions: list[dict[str, Any]] = []
        logged_empty_folio = False

        async def _enrich_one(raw_item: dict[str, Any], base_parsed: dict[str, Any]) -> None:
            nonlocal logged_empty_folio
            resv_id = base_parsed["resv_name_id"]
            detail_payload = None
            if self.settings.ohip_fetch_reservation_detail:
                try:
                    detail_payload = await ohip.get_reservation_detail(resort_code, resv_id)
                except Exception as exc:
                    logger.warning(
                        "[%s] Falha ao buscar detalhe da reserva %s (seguindo com resumo): %s",
                        resort_code,
                        resv_id,
                        exc,
                    )

            final_parsed = (
                parse_reservation(
                    resort_code, raw_item, detail_payload, excluded_room_types=excluded_types
                )
                or base_parsed
            )
            if final_parsed.get("is_pseudo_room"):
                return
            enriched_reservations.append(final_parsed)

            if final_parsed.get("packages"):
                all_transactions.extend(final_parsed["packages"])

            if (
                self.settings.ohip_fetch_folios
                and final_parsed.get("status_reserva") in FOLIO_ELIGIBLE_STATUSES
            ):
                try:
                    folio_payload = await ohip.get_reservation_folios(resort_code, resv_id)
                    postings = (
                        parse_folio_postings(resort_code, resv_id, folio_payload)
                        if folio_payload
                        else []
                    )
                    history_payload = None
                    if not postings and final_parsed.get("status_reserva") == "CHECKED OUT":
                        history_payload = await ohip.get_folio_history(resort_code, resv_id)
                        if history_payload:
                            postings = parse_folio_postings(resort_code, resv_id, history_payload)
                    if postings:
                        all_transactions.extend(postings)
                    elif not logged_empty_folio:
                        logged_empty_folio = True
                        diag_obj = history_payload or folio_payload
                        all_keys: set[str] = set()
                        _collect_all_keys(diag_obj, all_keys)
                        # Remove janelas vazias só para a amostra mostrar a janela real com saldo
                        compact = diag_obj
                        if isinstance(diag_obj, dict):
                            rfi = diag_obj.get("reservationFolioInformation")
                            if isinstance(rfi, dict) and isinstance(rfi.get("folioWindows"), list):
                                non_empty = [
                                    w for w in rfi["folioWindows"]
                                    if isinstance(w, dict) and w.get("emptyWindow") is False
                                ]
                                compact = {
                                    "non_empty_windows": non_empty[:2],
                                    "rfi_keys": list(rfi.keys()),
                                    "trxCodesInfo_sample": (diag_obj.get("trxCodesInfo") or [])[:5],
                                    "targeted_windows_count": len(diag_obj.get("_targetedWindows") or []),
                                }
                        sample = json.dumps(compact, ensure_ascii=False)[:1800]
                        if self._last_folio_diagnostic is None:
                            self._last_folio_diagnostic = {
                                "resort": resort_code,
                                "resv_name_id": resv_id,
                                "status_reserva": final_parsed.get("status_reserva"),
                                "working_instructions": ohip._folio_working_instructions,
                                "all_nested_keys": sorted(all_keys),
                                "sample": sample,
                            }
                        logger.info(
                            "[%s] Diagnóstico: fólio sem postings (resv=%s, status=%s, instructions=%s). Keys=%s | Amostra=%s",
                            resort_code,
                            resv_id,
                            final_parsed.get("status_reserva"),
                            ohip._folio_working_instructions,
                            sorted(all_keys),
                            sample,
                        )
                except Exception as exc:
                    logger.warning(
                        "[%s] Falha ao buscar fólio da reserva %s (seguindo sem lançamentos): %s",
                        resort_code,
                        resv_id,
                        exc,
                    )

        # Executa em sub-lotes de 50 tasks para manter consumo de memória baixo e atualizar heartbeat
        batch_size = 50
        for idx in range(0, len(to_enrich), batch_size):
            sub = to_enrich[idx : idx + batch_size]
            await asyncio.gather(*(_enrich_one(raw_i, base_p) for raw_i, base_p in sub))
            touch_heartbeat(self.settings)

        # 3. Persiste reservas e transações em staging
        resv_saved = self.repo.upsert_staging_reservations(enriched_reservations)

        # Deduplica transações por (resort, resv_name_id, posting_key) antes do upsert
        trx_dedup = {
            (t["resort"], t["resv_name_id"], t["posting_key"]): t for t in all_transactions
        }
        trx_saved = self.repo.upsert_staging_transactions(list(trx_dedup.values()))

        # 4. Busca perfis de hóspedes vinculados (crm/v1) evitando consultar perfis recém-sincronizados
        profile_ids = sorted(
            {
                str(r["primary_profile_id"])
                for r in enriched_reservations
                if r.get("primary_profile_id")
            }
        )
        recent_profiles = self.repo.get_recently_synced_profiles(profile_ids, max_age_hours=24)
        profiles_to_fetch = [pid for pid in profile_ids if pid not in recent_profiles]

        profiles_parsed: list[dict[str, Any]] = []

        async def _fetch_profile(pid: str) -> None:
            try:
                prof_json = await ohip.get_profile(pid, hotel_id=resort_code)
                if prof_json:
                    profiles_parsed.append(parse_profile(pid, prof_json))
            except Exception as exc:
                logger.warning(
                    "[%s] Falha ao buscar perfil %s (seguindo demais perfis): %s",
                    resort_code,
                    pid,
                    exc,
                )

        for idx in range(0, len(profiles_to_fetch), batch_size):
            sub_pids = profiles_to_fetch[idx : idx + batch_size]
            await asyncio.gather(*(_fetch_profile(pid) for pid in sub_pids))
            touch_heartbeat(self.settings)

        prof_saved = self.repo.upsert_staging_profiles(profiles_parsed)

        # 5. Busca detalhes das comandas/checks do Simphony POS gravados no OPERA (deduplicado por check_no)
        if self.settings.ohip_fetch_check_details:
            pending_checks = self.repo.get_pending_checks_for_resort(resort_code, limit=300)
            if pending_checks:
                checks_parsed: list[dict[str, Any]] = []

                async def _fetch_check(chk_no: str, r_id: int) -> None:
                    chk_json = await ohip.get_check_details(resort_code, chk_no)
                    if chk_json:
                        checks_parsed.append(
                            parse_check_details(resort_code, chk_no, r_id, chk_json)
                        )

                for idx in range(0, len(pending_checks), batch_size):
                    sub_chks = pending_checks[idx : idx + batch_size]
                    await asyncio.gather(*(_fetch_check(c_no, r_id) for c_no, r_id in sub_chks))
                    touch_heartbeat(self.settings)

                if checks_parsed:
                    chk_saved = self.repo.upsert_staging_check_details(checks_parsed)
                    logger.info(
                        "[%s] %d detalhe(s) de check do Simphony salvos em stg_ohip_check_details.",
                        resort_code,
                        chk_saved,
                    )

        return resv_saved, prof_saved, trx_saved

    # -------------------------------------------------------------------------
    # Modos Públicos de Execução
    # -------------------------------------------------------------------------
    async def run_incremental(self, filter_resort: Optional[str] = None) -> dict[str, Any]:
        """
        Execução incremental diária:
          Para cada resort ativo:
            - Busca check-outs recentes (últimos N dias de lookback)
            - Busca reservas criadas recentemente (novas vendas para qualquer data futura)
            - Busca chegadas próximas/recentes (lookback .. +30 dias)
          Em seguida consolida o DW.
        """
        touch_heartbeat(self.settings)
        resorts = self.repo.get_active_resorts(filter_resort)
        if not resorts:
            logger.warning("Nenhum resort ativo encontrado em crm_opera.cfg_resorts.")
            return {"status": "NO_RESORTS"}

        resort_codes = [r["resort_code"] for r in resorts]
        run_id = self.repo.start_run_log("INCREMENTAL", resort_codes)
        self._last_folio_diagnostic = None
        today = date.today()

        total_resv = 0
        total_prof = 0
        total_trx = 0

        try:
            async with OHIPClient(self.settings) as ohip:
                for r_cfg in resorts:
                    resort_code = r_cfg["resort_code"]
                    lookback = int(r_cfg.get("janela_lookback_dias") or 3)
                    win_start = today - timedelta(days=lookback)

                    logger.info(
                        "=== Iniciando extração incremental [%s] (lookback=%dd) ===",
                        resort_code,
                        lookback,
                    )

                    collected: list[dict[str, Any]] = []
                    # 1) Check-outs recentes (atualiza recorrência e consumo final de fólio)
                    async for item in ohip.iter_reservations_window(
                        resort_code, start_date=win_start, end_date=today, search_type="departure"
                    ):
                        collected.append(item)

                    # 2) Vendas criadas na janela (captura comportamento de compra e antecedência)
                    async for item in ohip.iter_reservations_window(
                        resort_code, start_date=win_start, end_date=today, search_type="created"
                    ):
                        collected.append(item)

                    # 3) Chegadas recentes e próximas (captura in-house, no-shows e cancelamentos de última hora)
                    async for item in ohip.iter_reservations_window(
                        resort_code,
                        start_date=win_start,
                        end_date=today + timedelta(days=30),
                        search_type="arrival",
                    ):
                        collected.append(item)

                    r_cnt, p_cnt, t_cnt = await self._process_reservations_batch(
                        ohip, resort_code, collected
                    )
                    total_resv += r_cnt
                    total_prof += p_cnt
                    total_trx += t_cnt
                    self.repo.update_watermark(resort_code, "INCREMENTAL")

            dw_totals = self.repo.transform_staging_to_dw()
            run_details: dict[str, Any] = dict(dw_totals)
            if self._last_folio_diagnostic is not None:
                run_details["folio_diagnostic"] = self._last_folio_diagnostic
            self.repo.finish_run_log(
                run_id,
                status="SUCCESS",
                reservas_count=total_resv,
                perfis_count=total_prof,
                transacoes_count=total_trx,
                details=run_details,
            )
            touch_heartbeat(self.settings)
            return {
                "run_id": str(run_id),
                "status": "SUCCESS",
                "reservas": total_resv,
                "perfis": total_prof,
                "transacoes": total_trx,
                "dw": dw_totals,
            }
        except Exception as exc:
            logger.exception("Falha durante execução incremental (run_id=%s)", run_id)
            self.repo.finish_run_log(
                run_id,
                status="FAILED",
                reservas_count=total_resv,
                perfis_count=total_prof,
                transacoes_count=total_trx,
                error_msg=str(exc),
            )
            raise

    async def run_backfill(
        self,
        *,
        start_date: date,
        end_date: date,
        filter_resort: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        Carga histórica fatiada em blocos (ex: 15 em 15 dias) para popular histórico multi-anual
        sem causar timeout nem gargalo no OHIP de produção.
        """
        touch_heartbeat(self.settings)
        resorts = self.repo.get_active_resorts(filter_resort)
        if not resorts:
            raise RuntimeError("Nenhum resort encontrado para backfill.")

        resort_codes = [r["resort_code"] for r in resorts]
        run_id = self.repo.start_run_log("BACKFILL", resort_codes)
        chunks = iter_date_chunks(start_date, end_date, self.settings.etl_backfill_chunk_days)

        total_resv = 0
        total_prof = 0
        total_trx = 0

        try:
            async with OHIPClient(self.settings) as ohip:
                for r_cfg in resorts:
                    resort_code = r_cfg["resort_code"]
                    use_async = bool(r_cfg.get("usar_async_api", False))

                    for c_start, c_end in chunks:
                        logger.info(
                            "[%s] Backfill janela %s -> %s (async=%s)...",
                            resort_code,
                            c_start.isoformat(),
                            c_end.isoformat(),
                            use_async,
                        )
                        if use_async:
                            summaries = await ohip.fetch_reservations_async_bulk(
                                resort_code, start_date=c_start, end_date=c_end
                            )
                        else:
                            summaries = [
                                item
                                async for item in ohip.iter_reservations_window(
                                    resort_code,
                                    start_date=c_start,
                                    end_date=c_end,
                                    search_type="arrival",
                                )
                            ]

                        r_cnt, p_cnt, t_cnt = await self._process_reservations_batch(
                            ohip, resort_code, summaries
                        )
                        total_resv += r_cnt
                        total_prof += p_cnt
                        total_trx += t_cnt
                        touch_heartbeat(self.settings)

                    self.repo.update_watermark(resort_code, "BACKFILL")

            dw_totals = self.repo.transform_staging_to_dw()
            self.repo.finish_run_log(
                run_id,
                status="SUCCESS",
                reservas_count=total_resv,
                perfis_count=total_prof,
                transacoes_count=total_trx,
                details={
                    "start_date": start_date.isoformat(),
                    "end_date": end_date.isoformat(),
                    **dw_totals,
                },
            )
            return {
                "run_id": str(run_id),
                "status": "SUCCESS",
                "reservas": total_resv,
                "perfis": total_prof,
                "transacoes": total_trx,
                "dw": dw_totals,
            }
        except Exception as exc:
            logger.exception("Falha durante backfill (run_id=%s)", run_id)
            self.repo.finish_run_log(
                run_id,
                status="FAILED",
                reservas_count=total_resv,
                perfis_count=total_prof,
                transacoes_count=total_trx,
                error_msg=str(exc),
            )
            raise

    def rebuild_dw_only(self) -> dict[str, int]:
        """Reprocessa apenas o SQL crm_staging -> crm_opera (útil após editar regras de consumo)."""
        run_id = self.repo.start_run_log("REBUILD_DW", ["ALL"])
        try:
            totals = self.repo.transform_staging_to_dw()
            self.repo.finish_run_log(run_id, status="SUCCESS", details=totals)
            return totals
        except Exception as exc:
            self.repo.finish_run_log(run_id, status="FAILED", error_msg=str(exc))
            raise
