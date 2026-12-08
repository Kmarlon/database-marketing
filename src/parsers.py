from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional


_NON_DIGITS = re.compile(r"\D+")

_SEXO_MAP = {
    "M": "Masculino",
    "MALE": "Masculino",
    "MASCULINO": "Masculino",
    "F": "Feminino",
    "FEMALE": "Feminino",
    "FEMININO": "Feminino",
    "U": "Não informado",
    "UNKNOWN": "Não informado",
    "O": "Outro",
}


_STATUS_NORMALIZE = {
    "CHECKEDOUT": "CHECKED OUT",
    "CHECKED_OUT": "CHECKED OUT",
    "CHECKEDIN": "CHECKED IN",
    "CHECKED_IN": "CHECKED IN",
    "INHOUSE": "IN HOUSE",
    "IN_HOUSE": "IN HOUSE",
    "NOSHOW": "NO SHOW",
    "NO_SHOW": "NO SHOW",
    "DUEIN": "DUE IN",
    "DUEOUT": "DUE OUT",
    "CANCELED": "CANCELLED",
}


# -----------------------------------------------------------------------------
# Normalização e Validação Algorítmica de CPF (Proteção contra CPFs dummy)
# -----------------------------------------------------------------------------
def normalize_cpf(raw_value: Optional[str]) -> tuple[Optional[str], Optional[str], bool]:
    """
    Recebe um documento bruto e retorna:
      (cpf_normalizado_11_digitos, cpf_formatado, cpf_valido)
    Rejeita sequências repetidas ('00000000000', '99999999999' etc.) e dígitos
    verificadores inválidos para impedir colisão de hóspedes distintos no DW.
    """
    if not raw_value:
        return None, None, False

    digits = _NON_DIGITS.sub("", str(raw_value))
    if len(digits) != 11:
        return None, None, False

    if digits == digits[0] * 11:
        return None, None, False

    # Validação dos 2 dígitos verificadores oficiais
    for pos in (9, 10):
        soma = sum(int(digits[idx]) * ((pos + 1) - idx) for idx in range(pos))
        resto = (soma * 10) % 11
        digito = 0 if resto == 10 else resto
        if digito != int(digits[pos]):
            return None, None, False

    formatted = f"{digits[:3]}.{digits[3:6]}.{digits[6:9]}-{digits[9:]}"
    return digits, formatted, True


# -----------------------------------------------------------------------------
# Utilitários de Parsing Seguro
# -----------------------------------------------------------------------------
def _parse_date(val: Any) -> Optional[date]:
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _parse_ts(val: Any) -> Optional[datetime]:
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        d = _parse_date(s)
        if not d:
            return None
        dt = datetime(d.year, d.month, d.day)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_decimal(val: Any) -> Optional[Decimal]:
    if val is None or val == "":
        return None
    if isinstance(val, dict):
        for key in ("amount", "amountAfterTax", "amountBeforeTax"):
            if val.get(key) not in (None, ""):
                val = val[key]
                break
        else:
            return None
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def _parse_positive_decimal(val: Any) -> Optional[Decimal]:
    amt = _parse_decimal(val)
    if amt is not None and amt > 0:
        return amt
    return None


def _parse_int(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def is_pseudo_room(
    summary_payload: dict[str, Any],
    detail_payload: Optional[dict[str, Any]] = None,
    excluded_room_types: Optional[set[str]] = None,
) -> bool:
    """
    Identifica reservas de pseudo quarto / Posting Master (ex.: roomType='PM' ou pseudoRoom=true),
    que representam contas internas/eventos/balcão e não devem entrar na análise de CRM.
    """
    excluded = excluded_room_types if excluded_room_types is not None else {"PM"}
    for payload in (detail_payload, summary_payload):
        if not isinstance(payload, dict):
            continue
        room_stay = payload.get("roomStay") or {}
        if not isinstance(room_stay, dict):
            continue
        if room_stay.get("pseudoRoom") is True:
            return True
        candidates = [room_stay.get("roomType"), room_stay.get("roomTypeCharged")]
        room_rates = room_stay.get("roomRates") or []
        if isinstance(room_rates, dict):
            room_rates = room_rates.get("roomRate") or []
        for rate in room_rates if isinstance(room_rates, list) else []:
            if not isinstance(rate, dict):
                continue
            if rate.get("pseudoRoom") is True:
                return True
            candidates.extend([rate.get("roomType"), rate.get("roomTypeCharged")])
        if any(str(c).strip().upper() in excluded for c in candidates if c):
            return True
    return False


_CANAL_PROFILE_PRIORITY = ("TRAVELAGENT", "SOURCE", "COMPANY", "GROUP")
_PROPERTY_CODES = {"CHARME", "CUMBUCO", "MAGNA", "TAIBA", "ICARAIZI"}


def _extract_canal_compra(
    resort: str,
    summary_payload: dict[str, Any],
    detail_payload: Optional[dict[str, Any]] = None,
) -> str:
    """
    Extrai o canal comercial priorizando Travel Agent -> Source -> Company -> Group
    em attachedProfiles / reservationProfiles, nunca gravando o código do hotel.
    """
    por_tipo: dict[str, str] = {}
    for payload in (summary_payload, detail_payload):
        if not isinstance(payload, dict):
            continue
        # 1) attachedProfiles (presente no resumo da listagem OHIP)
        attached = payload.get("attachedProfiles") or []
        if isinstance(attached, dict):
            attached = attached.get("attachedProfile") or []
        for prof in attached if isinstance(attached, list) else []:
            if not isinstance(prof, dict):
                continue
            ptype = str(prof.get("reservationProfileType") or "").strip().upper()
            pname = str(prof.get("name") or "").strip()
            if ptype and pname and ptype not in por_tipo:
                por_tipo[ptype] = pname

        # 2) reservationProfiles (presente no detalhe GET /rsv/v1/.../reservations/{id})
        resv_profs = payload.get("reservationProfiles") or {}
        if isinstance(resv_profs, dict):
            resv_profs = resv_profs.get("reservationProfile") or []
        for prof in resv_profs if isinstance(resv_profs, list) else []:
            if not isinstance(prof, dict):
                continue
            ptype = str(prof.get("reservationProfileType") or "").strip().upper()
            p_inner = prof.get("profile") or {}
            company_name = (
                (p_inner.get("company") or {}).get("companyName")
                if isinstance(p_inner, dict)
                else None
            )
            pname = str(prof.get("name") or company_name or "").strip()
            if ptype and pname and ptype not in por_tipo:
                por_tipo[ptype] = pname

    for pref in _CANAL_PROFILE_PRIORITY:
        if pref in por_tipo:
            return por_tipo[pref][:80]

    blocked = _PROPERTY_CODES | {resort.strip().upper()}
    for payload in (detail_payload, summary_payload):
        if not isinstance(payload, dict):
            continue
        rs = payload.get("roomStay") or {}
        if not isinstance(rs, dict):
            continue
        for cand in (
            rs.get("sourceCodeDescription"),
            rs.get("sourceCode"),
            rs.get("bookingChannelCode"),
            payload.get("bookingChannelCode"),
            rs.get("marketDescription"),
            rs.get("marketCode"),
        ):
            val = str(cand or "").strip()
            if val and val.upper() not in blocked:
                return val[:80]

    return "Direto"


def _extract_valor_reserva(
    summary_payload: dict[str, Any],
    detail_payload: Optional[dict[str, Any]],
    room_nights: Optional[int],
) -> Optional[Decimal]:
    """Extrai o valor total positivo da reserva usando todos os blocos tarifários do OHIP."""
    for payload in (detail_payload, summary_payload):
        if not isinstance(payload, dict):
            continue
        rs = payload.get("roomStay") or {}
        rev = payload.get("revenuesAndBalances") or {}
        for cand in (
            rs.get("totalAmount") if isinstance(rs, dict) else None,
            rs.get("total") if isinstance(rs, dict) else None,
            rev.get("totalRevenue") if isinstance(rev, dict) else None,
        ):
            amt = _parse_positive_decimal(cand)
            if amt is not None:
                return amt

        # Soma roomRates[].total ou roomRates[].rates.rate[].base
        room_rates = (rs.get("roomRates") or []) if isinstance(rs, dict) else []
        if isinstance(room_rates, dict):
            room_rates = room_rates.get("roomRate") or []
        if isinstance(room_rates, list) and room_rates:
            total_acc = Decimal("0.00")
            for rr in room_rates:
                if not isinstance(rr, dict):
                    continue
                rr_amt = _parse_positive_decimal(rr.get("total"))
                if rr_amt is not None:
                    total_acc += rr_amt
                    continue
                rates_block = rr.get("rates") or {}
                rate_list = rates_block.get("rate") if isinstance(rates_block, dict) else rates_block
                if isinstance(rate_list, list):
                    for r_item in rate_list:
                        if isinstance(r_item, dict):
                            base_amt = _parse_positive_decimal(r_item.get("base"))
                            if base_amt is not None:
                                total_acc += base_amt
            if total_acc > 0:
                return total_acc.quantize(Decimal("0.01"))

        # Fallback: diária (rateAmount) * room_nights
        if isinstance(rs, dict) and room_nights and room_nights > 0:
            diaria = _parse_positive_decimal(rs.get("rateAmount"))
            if diaria is not None:
                return (diaria * room_nights).quantize(Decimal("0.01"))

    # Último recurso: aceita 0.00 se veio explicitamente preenchido
    for payload in (detail_payload, summary_payload):
        if not isinstance(payload, dict):
            continue
        rs = payload.get("roomStay") or {}
        if isinstance(rs, dict):
            amt = _parse_decimal(rs.get("totalAmount")) or _parse_decimal(rs.get("total"))
            if amt is not None:
                return amt
    return None


def _extract_guest_counts(
    summary_payload: dict[str, Any],
    detail_payload: Optional[dict[str, Any]],
) -> tuple[Optional[int], Optional[int]]:
    """Extrai (qtd_adultos, qtd_criancas) de roomStay.guestCounts, adultCount/childCount e roomRates."""
    qtd_adultos: Optional[int] = None
    qtd_criancas: Optional[int] = None

    for payload in (detail_payload, summary_payload):
        if not isinstance(payload, dict):
            continue
        rs = payload.get("roomStay") or {}
        if not isinstance(rs, dict):
            rs = {}

        # 1) Campos planos adultCount / childCount (muito comuns no resumo OHIP)
        if qtd_adultos is None:
            qtd_adultos = _parse_int(rs.get("adultCount") if rs.get("adultCount") is not None else payload.get("adultCount"))
        if qtd_criancas is None:
            qtd_criancas = _parse_int(rs.get("childCount") if rs.get("childCount") is not None else payload.get("childCount"))

        # 2) Objeto ou lista guestCounts no roomStay ou roomRates[0]
        gc_candidates = [rs.get("guestCounts"), payload.get("guestCounts")]
        room_rates = rs.get("roomRates") or []
        if isinstance(room_rates, dict):
            room_rates = room_rates.get("roomRate") or []
        if isinstance(room_rates, list) and room_rates and isinstance(room_rates[0], dict):
            gc_candidates.append(room_rates[0].get("guestCounts"))
            if qtd_adultos is None:
                qtd_adultos = _parse_int(room_rates[0].get("adultCount"))
            if qtd_criancas is None:
                qtd_criancas = _parse_int(room_rates[0].get("childCount"))

        for gc in gc_candidates:
            if isinstance(gc, dict):
                if qtd_adultos is None:
                    qtd_adultos = _parse_int(gc.get("adults"))
                if qtd_criancas is None:
                    qtd_criancas = _parse_int(gc.get("children"))
            elif isinstance(gc, list) and (qtd_adultos is None or qtd_criancas is None):
                a_sum = 0
                c_sum = 0
                found_any = False
                for item in gc:
                    if not isinstance(item, dict):
                        continue
                    qual = str(item.get("ageQualifyingCode", "")).upper()
                    cnt = _parse_int(item.get("count")) or 0
                    if qual in ("ADULT", "10"):
                        a_sum += cnt
                        found_any = True
                    elif qual in ("CHILD", "8", "INFANT"):
                        c_sum += cnt
                        found_any = True
                if found_any:
                    if qtd_adultos is None:
                        qtd_adultos = a_sum
                    if qtd_criancas is None:
                        qtd_criancas = c_sum

        if qtd_adultos is not None and qtd_criancas is not None:
            break

    return qtd_adultos, qtd_criancas


# -----------------------------------------------------------------------------
# Extração de Reserva (rsv/v1 summary + detail)
# -----------------------------------------------------------------------------
def parse_reservation(
    resort: str,
    summary_payload: dict[str, Any],
    detail_payload: Optional[dict[str, Any]] = None,
    excluded_room_types: Optional[set[str]] = None,
) -> Optional[dict[str, Any]]:
    """Extrai campos estruturados da reserva e pacotes contratados a partir do payload OHIP."""
    src = detail_payload or summary_payload

    # 1. Identificadores (RESV_NAME_ID interno vs Confirmation Number visível)
    id_list = src.get("reservationIdList") or summary_payload.get("reservationIdList") or []
    if isinstance(id_list, dict):
        id_list = [id_list]

    resv_name_id: Optional[int] = None
    confirmation_no: Optional[str] = None

    for item in id_list:
        id_type = str(item.get("type", "")).upper()
        id_val = str(item.get("id", "")).strip()
        if not id_val:
            continue
        if id_type in ("RESERVATION", "INTERNAL", "RESV_NAME_ID") and id_val.isdigit():
            resv_name_id = int(id_val)
        elif id_type in ("CONFIRMATION", "EXTERNAL"):
            confirmation_no = id_val

    if resv_name_id is None:
        for item in id_list:
            id_val = str(item.get("id", "")).strip()
            if id_val.isdigit():
                resv_name_id = int(id_val)
                break

    if resv_name_id is None:
        return None

    numero_reserva = confirmation_no or str(resv_name_id)

    # 2. Hóspede Principal (Profile ID)
    primary_profile_id: Optional[str] = None
    guests = src.get("reservationGuests") or summary_payload.get("reservationGuests") or []
    if isinstance(guests, dict):
        guests = [guests]

    for guest in guests:
        is_primary = guest.get("primary", True)
        prof_info = guest.get("profileInfo") or {}
        prof_ids = prof_info.get("profileIdList") or []
        if isinstance(prof_ids, dict):
            prof_ids = [prof_ids]
        candidate_id = None
        for pid in prof_ids:
            val = str(pid.get("id", "")).strip()
            if val:
                candidate_id = val
                break
        if candidate_id and is_primary:
            primary_profile_id = candidate_id
            break
        if candidate_id and not primary_profile_id:
            primary_profile_id = candidate_id

    # Fallback para resumos planos de listagem OHIP
    if not primary_profile_id:
        guest_summary = summary_payload.get("roomStay", {}).get("guestProfileId") or summary_payload.get("guestProfileId")
        if guest_summary:
            primary_profile_id = str(guest_summary).strip()

    # 3. Estadia, Datas, Valores, Canal e Tarifa
    room_stay = src.get("roomStay") or summary_payload.get("roomStay") or {}
    time_span = room_stay.get("timeSpan") or summary_payload.get("timeSpan") or {}

    data_checkin = _parse_date(
        room_stay.get("arrivalDate")
        or time_span.get("startDate")
        or src.get("arrivalDate")
    )
    data_checkout = _parse_date(
        room_stay.get("departureDate")
        or time_span.get("endDate")
        or src.get("departureDate")
    )
    data_compra = _parse_date(
        src.get("createDateTime")
        or summary_payload.get("createDateTime")
        or src.get("bookingDate")
    )
    last_modify_ts = _parse_ts(
        src.get("lastModifyDateTime")
        or summary_payload.get("lastModifyDateTime")
        or src.get("createDateTime")
    )

    raw_status = str(
        src.get("reservationStatus")
        or summary_payload.get("reservationStatus")
        or src.get("computedReservationStatus")
        or room_stay.get("roomStayStatus")
        or "UNKNOWN"
    ).strip().upper()
    status_reserva = _STATUS_NORMALIZE.get(raw_status, raw_status)

    # Room nights
    room_nights = _parse_int(room_stay.get("numberOfNights") or time_span.get("durationInDays"))
    if room_nights is None and data_checkin and data_checkout:
        room_nights = max(0, (data_checkout - data_checkin).days)

    # Valor total da reserva (totalAmount, total, totalRevenue, roomRates ou diária * noites)
    valor_reserva = _extract_valor_reserva(summary_payload, detail_payload, room_nights)

    # Tarifa utilizada (Rate Plan Code)
    tarifa_utilizada: Optional[str] = room_stay.get("ratePlanCode") or summary_payload.get("ratePlanCode")
    if not tarifa_utilizada:
        room_rates = room_stay.get("roomRates") or []
        if isinstance(room_rates, list) and room_rates:
            tarifa_utilizada = room_rates[0].get("ratePlanCode")

    # Canal de compra (prioriza TravelAgent -> Source -> Company -> Group; nunca grava código do hotel)
    canal_compra = _extract_canal_compra(resort, summary_payload, detail_payload)

    # Contagem de hóspedes (Adultos / Crianças)
    qtd_adultos, qtd_criancas = _extract_guest_counts(summary_payload, detail_payload)

    # 4. Pacotes contratados na própria reserva (Add-ons / Experiências)
    packages_raw = (
        src.get("reservationPackages")
        or room_stay.get("packages")
        or src.get("packages")
        or []
    )
    if isinstance(packages_raw, dict):
        packages_raw = packages_raw.get("package") or [packages_raw]

    packages_parsed: list[dict[str, Any]] = []
    for idx, pkg in enumerate(packages_raw):
        if not isinstance(pkg, dict):
            continue
        pkg_code = str(pkg.get("packageCode") or pkg.get("code") or "").strip()
        pkg_desc = str(pkg.get("description") or pkg.get("shortDescription") or pkg_code).strip()
        if not pkg_code and not pkg_desc:
            continue
        pkg_amt = _parse_decimal(pkg.get("totalAmount") or pkg.get("amount") or pkg.get("price"))
        pkg_date = _parse_date(pkg.get("startDate") or data_checkin)
        posting_key = f"PKG:{pkg_code or idx}:{pkg_date or 'NA'}"
        packages_parsed.append(
            {
                "resort": resort,
                "resv_name_id": resv_name_id,
                "posting_key": posting_key[:120],
                "origem_lancamento": "PACKAGE",
                "trx_code": str(pkg.get("transactionCode") or "").strip() or None,
                "package_code": pkg_code or None,
                "revenue_group": None,
                "descricao": pkg_desc or None,
                "valor_lancamento": pkg_amt,
                "data_lancamento": pkg_date,
                "payload_json": pkg,
            }
        )

    return {
        "resort": resort,
        "resv_name_id": resv_name_id,
        "numero_reserva": numero_reserva,
        "primary_profile_id": primary_profile_id,
        "status_reserva": status_reserva,
        "data_compra": data_compra,
        "data_checkin": data_checkin,
        "data_checkout": data_checkout,
        "room_nights": room_nights,
        "valor_reserva": valor_reserva,
        "tarifa_utilizada": tarifa_utilizada,
        "canal_compra": canal_compra,
        "qtd_adultos": qtd_adultos,
        "qtd_criancas": qtd_criancas,
        "is_pseudo_room": is_pseudo_room(summary_payload, detail_payload, excluded_room_types),
        "last_modify_ts": last_modify_ts,
        "payload_resumo": summary_payload,
        "payload_detalhe": detail_payload,
        "packages": packages_parsed,
    }


# -----------------------------------------------------------------------------
# Extração de Perfil de Hóspede (crm/v1)
# -----------------------------------------------------------------------------
def _extract_cpf_from_profile(customer: dict[str, Any], profile_block: dict[str, Any]) -> Optional[str]:
    """
    Inspeciona todos os campos usados no OPERA Cloud Brasil para armazenar CPF:
      1. taxInfo.tax1No / tax2No (padrão fiscal brasileiro no OPERA)
      2. identifications[] com idType CPF / TAX_ID / FISCAL / DOCUMENTO
      3. personName / legalCompany / keywords com tipo CPF
      4. Qualquer outro número de identificação que passe na validação algorítmica de CPF
    """
    candidates: list[str] = []

    tax_info = customer.get("taxInfo") or profile_block.get("taxInfo") or {}
    for k in ("tax1No", "tax2No", "taxId", "federalTaxId"):
        val = tax_info.get(k) or customer.get(k)
        if val:
            candidates.append(str(val))

    identifications = (
        customer.get("identifications")
        or profile_block.get("identifications")
        or profile_block.get("identificationList")
        or []
    )
    if isinstance(identifications, dict):
        identifications = identifications.get("identificationInfo") or [identifications]

    fallback_ids: list[str] = []
    for ident in identifications:
        if not isinstance(ident, dict):
            continue
        info = ident.get("identification") or ident
        id_type = str(info.get("idType") or info.get("type") or "").upper()
        id_number = str(info.get("idNumber") or info.get("number") or "").strip()
        if not id_number:
            continue
        if any(tag in id_type for tag in ("CPF", "TAX", "FISC", "DOC")):
            candidates.append(id_number)
        else:
            fallback_ids.append(id_number)

    keywords = profile_block.get("keywords") or customer.get("keywords") or []
    if isinstance(keywords, list):
        for kw in keywords:
            if isinstance(kw, dict) and "CPF" in str(kw.get("type", "")).upper():
                if kw.get("keyword"):
                    candidates.append(str(kw["keyword"]))

    candidates.extend(fallback_ids)

    # Prioriza o primeiro candidato que seja um CPF matematicamente válido
    for raw in candidates:
        _, _, is_valid = normalize_cpf(raw)
        if is_valid:
            return raw

    return candidates[0] if candidates else None


def parse_profile(profile_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Extrai dados demográficos, contato, endereço e CPF de GET /crm/v1/profiles/{id}."""
    profile_details = payload.get("profileDetails") or payload.get("profile") or payload
    if isinstance(profile_details, list) and profile_details:
        profile_details = profile_details[0]

    customer = profile_details.get("customer") or {}
    person_name = customer.get("personName") or []
    if isinstance(person_name, dict):
        person_name = [person_name]

    nome_completo: Optional[str] = None
    for pn in person_name:
        parts = [
            str(pn.get("givenName") or "").strip(),
            str(pn.get("middleName") or "").strip(),
            str(pn.get("surname") or "").strip(),
        ]
        full = " ".join(p for p in parts if p)
        if full:
            nome_completo = full
            break

    if not nome_completo:
        company = profile_details.get("company") or {}
        nome_completo = company.get("companyName") or customer.get("fullName")

    # CPF e validação
    cpf_bruto = _extract_cpf_from_profile(customer, profile_details)
    cpf_normalizado, cpf_formatado, cpf_valido = normalize_cpf(cpf_bruto)

    # Email principal
    email: Optional[str] = None
    telephones_or_emails = (
        profile_details.get("emails")
        or profile_details.get("electronicAddresses")
        or {}
    )
    email_list = (
        telephones_or_emails.get("emailInfo")
        if isinstance(telephones_or_emails, dict)
        else telephones_or_emails
    ) or []
    if isinstance(email_list, list):
        for em in email_list:
            em_obj = em.get("email") if isinstance(em, dict) and "email" in em else em
            if isinstance(em_obj, dict):
                addr = str(em_obj.get("emailAddress") or em_obj.get("value") or "").strip()
                is_primary = bool(em_obj.get("primaryInd") or em.get("primaryInd"))
                if addr and "@" in addr:
                    email = addr.lower()
                    if is_primary:
                        break
            elif isinstance(em_obj, str) and "@" in em_obj:
                email = em_obj.strip().lower()
                break

    # Dados demográficos
    raw_gender = str(customer.get("gender") or "").strip().upper()
    sexo = _SEXO_MAP.get(raw_gender, raw_gender.title() if raw_gender else None)
    raw_birth = _parse_date(customer.get("birthDate"))
    # O OPERA Cloud retorna '1800-01-01' (com birthDateMasked='XX/XX/XX') quando a role OHIP
    # não possui permissão de visualização de dados sensíveis (View Sensitive Information on Profile).
    if raw_birth is not None and raw_birth.year <= 1900:
        data_nascimento = None
    else:
        data_nascimento = raw_birth

    estado_civil = customer.get("maritalStatus") or None
    citizen_country = customer.get("citizenCountry")
    if isinstance(citizen_country, dict):
        citizen_country_val = citizen_country.get("value") or citizen_country.get("code")
    else:
        citizen_country_val = citizen_country
    nacionalidade = (
        customer.get("nationality")
        or customer.get("citizenCountryName")
        or citizen_country_val
        or None
    )

    # Endereço principal
    cidade: Optional[str] = None
    estado: Optional[str] = None
    pais: Optional[str] = None
    addresses_block = profile_details.get("addresses") or {}
    addr_list = (
        addresses_block.get("addressInfo")
        if isinstance(addresses_block, dict)
        else addresses_block
    ) or []
    if isinstance(addr_list, list):
        for ad in addr_list:
            ad_obj = ad.get("address") if isinstance(ad, dict) and "address" in ad else ad
            if not isinstance(ad_obj, dict):
                continue
            c_city = str(ad_obj.get("cityName") or "").strip() or None
            c_state = str(ad_obj.get("state") or ad_obj.get("stateProv") or "").strip() or None
            country_raw = ad_obj.get("country")
            if isinstance(country_raw, dict):
                c_country = str(country_raw.get("code") or country_raw.get("value") or "").strip() or None
            else:
                c_country = str(country_raw or "").strip() or None

            if c_city or c_state or c_country:
                cidade, estado, pais = c_city, c_state, c_country
                if ad_obj.get("primaryInd") or ad.get("primaryInd"):
                    break

    last_modify_ts = _parse_ts(
        profile_details.get("lastModifyDateTime")
        or payload.get("lastModifyDateTime")
    )

    return {
        "profile_id": str(profile_id),
        "cpf_bruto": cpf_bruto[:40] if cpf_bruto else None,
        "cpf_normalizado": cpf_normalizado,
        "cpf_formatado": cpf_formatado,
        "cpf_valido": cpf_valido,
        "nome_completo": nome_completo,
        "email": email,
        "sexo": sexo,
        "data_nascimento": data_nascimento,
        "estado_civil": str(estado_civil)[:50] if estado_civil else None,
        "nacionalidade": str(nacionalidade)[:60] if nacionalidade else None,
        "cidade": cidade[:100] if cidade else None,
        "estado": estado[:60] if estado else None,
        "pais": pais[:60] if pais else None,
        "last_modify_ts": last_modify_ts,
        "payload_json": payload,
    }


# -----------------------------------------------------------------------------
# Extração de Fólios e Lançamentos (csh/v1)
# -----------------------------------------------------------------------------
def _index_trx_codes(payload: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Indexa a tabela auxiliar trxCodesInfo (inclusive dentro de _targetedWindows) por transactionCode."""
    index: dict[str, dict[str, str]] = {}

    def _collect(node: Any) -> None:
        if not isinstance(node, dict):
            return
        raw_codes = node.get("trxCodesInfo") or node.get("transactionCodes") or []
        if isinstance(raw_codes, dict):
            raw_codes = raw_codes.get("trxCodeInfo") or raw_codes.get("transactionCode") or [raw_codes]
        if isinstance(raw_codes, list):
            for item in raw_codes:
                if not isinstance(item, dict):
                    continue
                code = str(item.get("transactionCode") or item.get("code") or "").strip().upper()
                if not code:
                    continue
                index[code] = {
                    "description": str(item.get("description") or "").strip(),
                    "group": str(
                        item.get("transactionGroup")
                        or item.get("groupCode")
                        or item.get("revenueGroup")
                        or ""
                    ).strip(),
                    "subgroup": str(item.get("transactionSubGroup") or item.get("subGroupCode") or "").strip(),
                }
        for tw in node.get("_targetedWindows") or []:
            _collect(tw)

    _collect(payload)
    return index


def _iter_postings_recursive(node: Any) -> list[dict[str, Any]]:
    """Percorre recursivamente qualquer estrutura JSON do csh/v1 em busca de blocos `postings`."""
    found: list[dict[str, Any]] = []
    if isinstance(node, list):
        for item in node:
            found.extend(_iter_postings_recursive(item))
        return found
    if not isinstance(node, dict):
        return found

    for key, val in node.items():
        if key == "postings" and val is not None:
            postings = val
            if isinstance(postings, dict):
                postings = postings.get("posting") or [postings]
            if isinstance(postings, list):
                for p in postings:
                    if isinstance(p, dict):
                        found.append(p)
        elif isinstance(val, (dict, list)) and key not in ("trxCodesInfo", "transactionCodes", "links"):
            found.extend(_iter_postings_recursive(val))
    return found


def parse_folio_postings(
    resort: str, resv_name_id: int, payload: dict[str, Any]
) -> list[dict[str, Any]]:
    """Extrai lançamentos financeiros (postings) de todas as janelas de fólio da reserva."""
    results: list[dict[str, Any]] = []
    trx_index = _index_trx_codes(payload)
    postings = _iter_postings_recursive(payload)

    for p_idx, post in enumerate(postings):
        trx_no = str(
            post.get("transactionNo")
            or post.get("postingId")
            or post.get("uniqueId")
            or ""
        ).strip()
        trx_code = str(post.get("transactionCode") or post.get("trxCode") or "").strip()
        trx_meta = trx_index.get(trx_code.upper(), {})

        pkg_code = str(post.get("packageCode") or "").strip()
        rev_group = str(
            post.get("revenueGroup")
            or post.get("transactionGroup")
            or post.get("trxGroup")
            or post.get("groupCode")
            or trx_meta.get("group")
            or post.get("transactionType")
            or ""
        ).strip()

        desc_parts = [
            str(
                post.get("transactionCodeDescription")
                or post.get("description")
                or trx_meta.get("description")
                or ""
            ).strip(),
            str(post.get("postingReference") or post.get("reference") or "").strip(),
            str(post.get("postingRemark") or post.get("remark") or "").strip(),
        ]
        desc = " - ".join(dict.fromkeys(p for p in desc_parts if p)) or trx_code

        amt = (
            _parse_decimal(post.get("postedAmount"))
            or _parse_decimal(post.get("netAmount"))
            or _parse_decimal(post.get("grossAmount"))
            or _parse_decimal(post.get("price"))
            or _parse_decimal(post.get("amount"))
            or _parse_decimal(post.get("debitAmount"))
        )
        trx_date = _parse_date(post.get("postingDate") or post.get("transactionDate"))

        if trx_no:
            posting_key = f"FOLIO:{trx_no}"
        else:
            fingerprint = hashlib.sha1(
                f"{p_idx}:{trx_code}:{trx_date}:{amt}:{desc}".encode("utf-8")
            ).hexdigest()[:16]
            posting_key = f"FOLIO_HASH:{fingerprint}"

        results.append(
            {
                "resort": resort,
                "resv_name_id": resv_name_id,
                "posting_key": posting_key[:120],
                "origem_lancamento": "FOLIO",
                "trx_code": trx_code[:40] if trx_code else None,
                "package_code": pkg_code[:40] if pkg_code else None,
                "revenue_group": rev_group[:40] if rev_group else None,
                "descricao": desc or None,
                "valor_lancamento": amt,
                "data_lancamento": trx_date,
                "payload_json": post,
            }
        )

    return results


# -----------------------------------------------------------------------------
# Extração de Detalhes de Check / Comanda do Simphony (csh/v1/check/{checkNo})
# -----------------------------------------------------------------------------
_SIMPHONY_DATE_RE = re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b")


def parse_check_details(
    resort: str,
    check_no: str,
    resv_name_id: Optional[int],
    payload: dict[str, Any],
) -> dict[str, Any]:
    """
    Extrai o texto detalhado da comanda do Simphony (`checkDetailsInfo` / `checkText`) gravado no OPERA.
    Remove eventual `checkImage` base64 do payload_json para não inflar o PostgreSQL.
    """
    raw_info = payload.get("checkDetailsInfo")
    details = payload.get("checkDetails") or payload.get("guestCheckDetails") or payload
    if isinstance(details, list) and details:
        details = details[0]
    if not isinstance(details, dict):
        details = {}

    if isinstance(raw_info, str) and raw_info.strip():
        check_text: Optional[str] = raw_info.strip()
    else:
        check_text = str(
            details.get("checkText")
            or details.get("text")
            or details.get("receiptText")
            or ""
        ).strip() or None

    check_date = _parse_date(details.get("checkDate") or details.get("businessDate"))
    if check_date is None and check_text:
        m = _SIMPHONY_DATE_RE.search(check_text)
        if m:
            mm, dd, yyyy = int(m.group(1)), int(m.group(2)), int(m.group(3))
            try:
                check_date = date(yyyy, mm, dd)
            except ValueError:
                pass

    tem_imagem = bool(details.get("checkImage"))

    clean_payload = dict(payload)
    if isinstance(clean_payload.get("checkDetails"), dict) and "checkImage" in clean_payload["checkDetails"]:
        clean_details = dict(clean_payload["checkDetails"])
        clean_details["checkImage"] = "<omitted_base64>"
        clean_payload["checkDetails"] = clean_details
    elif "checkImage" in clean_payload:
        clean_payload["checkImage"] = "<omitted_base64>"

    return {
        "resort": resort,
        "check_no": str(check_no)[:80],
        "resv_name_id": resv_name_id,
        "check_date": check_date,
        "check_text": check_text,
        "tem_imagem": tem_imagem,
        "payload_json": clean_payload,
    }
