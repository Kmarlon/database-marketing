from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
import yaml

from src.config import BASE_DIR, Settings

logger = logging.getLogger("carmel_etl.db")

SQL_DIR = BASE_DIR / "sql"


class DatabaseRepository:
    """Camada de persistência PostgreSQL (Staging, Configuração e Transformação DW)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def connect(self) -> psycopg.Connection[Any]:
        return psycopg.connect(self.settings.pg_conninfo, row_factory=dict_row)

    # -------------------------------------------------------------------------
    # Migrações DDL e Sincronização de Mapeamentos YAML
    # -------------------------------------------------------------------------
    def init_schema(self) -> None:
        sql_files = [
            SQL_DIR / "01_staging_and_config.sql",
            SQL_DIR / "02_dw_and_views.sql",
            SQL_DIR / "04_copilot_tables.sql",
        ]
        with self.connect() as conn:
            with conn.cursor() as cur:
                for sql_path in sql_files:
                    logger.info("Aplicando DDL: %s", sql_path.name)
                    cur.execute(sql_path.read_text(encoding="utf-8"))
            conn.commit()
        logger.info("Schemas crm_staging e crm_opera inicializados com sucesso.")

    def sync_mappings_from_yaml(self, yaml_path: Optional[Path] = None) -> None:
        target = yaml_path or self.settings.mappings_file
        if not target.exists():
            logger.warning("Arquivo de mapeamento não encontrado em %s; pulando sync.", target)
            return

        content = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
        resorts = content.get("resorts") or []
        mapeamentos = content.get("mapeamentos_consumo") or []

        with self.connect() as conn:
            with conn.cursor() as cur:
                for r in resorts:
                    cur.execute(
                        """
                        INSERT INTO crm_opera.cfg_resorts (
                            resort_code, nome_exibicao, destino_exibicao, ativo,
                            usar_async_api, janela_lookback_dias, janela_lookahead_dias, atualizado_em
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                        ON CONFLICT (resort_code) DO UPDATE SET
                            nome_exibicao         = EXCLUDED.nome_exibicao,
                            destino_exibicao      = EXCLUDED.destino_exibicao,
                            ativo                 = EXCLUDED.ativo,
                            usar_async_api        = EXCLUDED.usar_async_api,
                            janela_lookback_dias  = EXCLUDED.janela_lookback_dias,
                            janela_lookahead_dias = EXCLUDED.janela_lookahead_dias,
                            atualizado_em         = NOW();
                        """,
                        (
                            str(r["resort_code"]).strip().upper(),
                            str(r["nome_exibicao"]).strip(),
                            str(r.get("destino_exibicao") or r["nome_exibicao"]).strip(),
                            bool(r.get("ativo", True)),
                            bool(r.get("usar_async_api", False)),
                            int(r.get("janela_lookback_dias", 3)),
                            int(r.get("janela_lookahead_dias", 365)),
                        ),
                    )

                for m in mapeamentos:
                    cur.execute(
                        """
                        INSERT INTO crm_opera.cfg_mapeamento_consumo (
                            resort_code, tipo_regra, valor_regra, categoria_crm,
                            marcar_exp_adicional, nome_experiencia, ignorar_estorno_zero, ativo, atualizado_em
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
                        ON CONFLICT (resort_code, tipo_regra, valor_regra, categoria_crm) DO UPDATE SET
                            marcar_exp_adicional = EXCLUDED.marcar_exp_adicional,
                            nome_experiencia     = EXCLUDED.nome_experiencia,
                            ignorar_estorno_zero = EXCLUDED.ignorar_estorno_zero,
                            ativo                = EXCLUDED.ativo,
                            atualizado_em        = NOW();
                        """,
                        (
                            str(m.get("resort_code", "*")).strip().upper(),
                            str(m["tipo_regra"]).strip().upper(),
                            str(m["valor_regra"]).strip(),
                            str(m["categoria_crm"]).strip().upper(),
                            bool(m.get("marcar_exp_adicional", False)),
                            m.get("nome_experiencia"),
                            bool(m.get("ignorar_estorno_zero", True)),
                            bool(m.get("ativo", True)),
                        ),
                    )
            conn.commit()

        logger.info(
            "Sincronização YAML concluída (%d resorts, %d regras de consumo).",
            len(resorts),
            len(mapeamentos),
        )

    def get_active_resorts(self, filter_resort: Optional[str] = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            with conn.cursor() as cur:
                if filter_resort:
                    cur.execute(
                        """
                        SELECT * FROM crm_opera.cfg_resorts
                        WHERE UPPER(resort_code) = UPPER(%s)
                        ORDER BY resort_code;
                        """,
                        (filter_resort,),
                    )
                else:
                    cur.execute(
                        """
                        SELECT * FROM crm_opera.cfg_resorts
                        WHERE ativo = TRUE
                        ORDER BY resort_code;
                        """
                    )
                return list(cur.fetchall())

    # -------------------------------------------------------------------------
    # Logs de Execução e Watermarks
    # -------------------------------------------------------------------------
    def start_run_log(self, modo_execucao: str, resorts: list[str]) -> uuid.UUID:
        run_id = uuid.uuid4()
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO crm_staging.etl_execucao_log (
                        run_id, modo_execucao, status, resorts_processados
                    ) VALUES (%s, %s, 'RUNNING', %s);
                    """,
                    (run_id, modo_execucao, ",".join(resorts)),
                )
            conn.commit()
        return run_id

    def finish_run_log(
        self,
        run_id: uuid.UUID,
        *,
        status: str,
        reservas_count: int = 0,
        perfis_count: int = 0,
        transacoes_count: int = 0,
        error_msg: Optional[str] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE crm_staging.etl_execucao_log
                    SET finalizado_em        = NOW(),
                        status               = %s,
                        reservas_extraidas   = %s,
                        perfis_extraidos     = %s,
                        transacoes_extraidas = %s,
                        mensagem_erro        = %s,
                        detalhes_json        = %s
                    WHERE run_id = %s;
                    """,
                    (
                        status,
                        reservas_count,
                        perfis_count,
                        transacoes_count,
                        error_msg,
                        Jsonb(details) if details else None,
                        run_id,
                    ),
                )
            conn.commit()

    def update_watermark(self, resort: str, entidade: str, ts: Optional[datetime] = None) -> None:
        ref = ts or datetime.now(timezone.utc)
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO crm_staging.etl_watermark (resort, entidade, ultimo_timestamp, atualizado_em)
                    VALUES (%s, %s, %s, NOW())
                    ON CONFLICT (resort, entidade) DO UPDATE SET
                        ultimo_timestamp = EXCLUDED.ultimo_timestamp,
                        atualizado_em    = NOW();
                    """,
                    (resort, entidade, ref),
                )
            conn.commit()

    # -------------------------------------------------------------------------
    # Cache de Modificação para Evitar Re-Consultas Desnecessárias no OHIP
    # -------------------------------------------------------------------------
    def get_existing_reservation_timestamps(
        self, resort: str, resv_ids: list[int]
    ) -> dict[int, Optional[datetime]]:
        if not resv_ids:
            return {}
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT resv_name_id, last_modify_ts
                    FROM crm_staging.stg_ohip_reservas
                    WHERE resort = %s AND resv_name_id = ANY(%s);
                    """,
                    (resort, resv_ids),
                )
                return {int(row["resv_name_id"]): row["last_modify_ts"] for row in cur.fetchall()}

    def get_reservations_with_folios(self, resort: str, resv_ids: list[int]) -> set[int]:
        """Retorna resv_name_id que já possuem ao menos um lançamento FOLIO salvo em staging."""
        if not resv_ids:
            return set()
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT resv_name_id
                    FROM crm_staging.stg_ohip_transacoes
                    WHERE resort = %s
                      AND origem_lancamento = 'FOLIO'
                      AND resv_name_id = ANY(%s);
                    """,
                    (resort, resv_ids),
                )
                return {int(row["resv_name_id"]) for row in cur.fetchall()}

    def get_pending_checks_for_resort(self, resort: str, limit: int = 300) -> list[tuple[str, int]]:
        """
        Retorna pares (check_no, resv_name_id) presentes em stg_ohip_transacoes (Simphony)
        que ainda não foram consultados em stg_ohip_check_details.
        """
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT
                        t.payload_json->>'checkNo' AS check_no,
                        t.resv_name_id
                    FROM crm_staging.stg_ohip_transacoes t
                    LEFT JOIN crm_staging.stg_ohip_check_details c
                           ON c.resort = t.resort
                          AND c.check_no = t.payload_json->>'checkNo'
                    WHERE t.resort = %s
                      AND t.origem_lancamento = 'FOLIO'
                      AND NULLIF(TRIM(t.payload_json->>'checkNo'), '') IS NOT NULL
                      AND c.check_no IS NULL
                    LIMIT %s;
                    """,
                    (resort, limit),
                )
                return [
                    (str(row["check_no"]).strip(), int(row["resv_name_id"]))
                    for row in cur.fetchall()
                ]

    def upsert_staging_check_details(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO crm_staging.stg_ohip_check_details (
                        resort, check_no, resv_name_id, check_date,
                        check_text, tem_imagem, payload_json, ingested_at
                    ) VALUES (
                        %s, %s, %s, %s,
                        %s, %s, %s, NOW()
                    )
                    ON CONFLICT (resort, check_no) DO UPDATE SET
                        resv_name_id = COALESCE(EXCLUDED.resv_name_id, crm_staging.stg_ohip_check_details.resv_name_id),
                        check_date   = COALESCE(EXCLUDED.check_date, crm_staging.stg_ohip_check_details.check_date),
                        check_text   = COALESCE(EXCLUDED.check_text, crm_staging.stg_ohip_check_details.check_text),
                        tem_imagem   = EXCLUDED.tem_imagem,
                        payload_json = EXCLUDED.payload_json,
                        ingested_at  = NOW();
                    """,
                    [
                        (
                            c["resort"],
                            c["check_no"],
                            c["resv_name_id"],
                            c["check_date"],
                            c["check_text"],
                            c["tem_imagem"],
                            Jsonb(c["payload_json"]) if c.get("payload_json") else None,
                        )
                        for c in rows
                    ],
                )
            conn.commit()
        return len(rows)

    def get_recently_synced_profiles(self, profile_ids: list[str], max_age_hours: int = 24) -> set[str]:
        """Retorna profile_ids já sincronizados recentemente em staging para poupar chamadas à API crm/v1."""
        if not profile_ids:
            return set()
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT profile_id
                    FROM crm_staging.stg_ohip_perfis
                    WHERE profile_id = ANY(%s)
                      AND ingested_at >= NOW() - (%s || ' hours')::INTERVAL;
                    """,
                    (profile_ids, str(max_age_hours)),
                )
                return {str(row["profile_id"]) for row in cur.fetchall()}

    # -------------------------------------------------------------------------
    # Upsert Batch na Camada de Staging
    # -------------------------------------------------------------------------
    def upsert_staging_reservations(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO crm_staging.stg_ohip_reservas (
                        resort, resv_name_id, numero_reserva, primary_profile_id,
                        status_reserva, data_compra, data_checkin, data_checkout,
                        room_nights, valor_reserva, tarifa_utilizada, canal_compra,
                        qtd_adultos, qtd_criancas, last_modify_ts,
                        payload_resumo, payload_detalhe, ingested_at
                    ) VALUES (
                        %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, NOW()
                    )
                    ON CONFLICT (resort, resv_name_id) DO UPDATE SET
                        numero_reserva     = EXCLUDED.numero_reserva,
                        primary_profile_id = COALESCE(EXCLUDED.primary_profile_id, crm_staging.stg_ohip_reservas.primary_profile_id),
                        status_reserva     = EXCLUDED.status_reserva,
                        data_compra        = COALESCE(EXCLUDED.data_compra, crm_staging.stg_ohip_reservas.data_compra),
                        data_checkin       = EXCLUDED.data_checkin,
                        data_checkout      = EXCLUDED.data_checkout,
                        room_nights        = EXCLUDED.room_nights,
                        valor_reserva      = COALESCE(EXCLUDED.valor_reserva, crm_staging.stg_ohip_reservas.valor_reserva),
                        tarifa_utilizada   = COALESCE(EXCLUDED.tarifa_utilizada, crm_staging.stg_ohip_reservas.tarifa_utilizada),
                        canal_compra       = COALESCE(EXCLUDED.canal_compra, crm_staging.stg_ohip_reservas.canal_compra),
                        qtd_adultos        = EXCLUDED.qtd_adultos,
                        qtd_criancas       = EXCLUDED.qtd_criancas,
                        last_modify_ts     = EXCLUDED.last_modify_ts,
                        payload_resumo     = EXCLUDED.payload_resumo,
                        payload_detalhe    = COALESCE(EXCLUDED.payload_detalhe, crm_staging.stg_ohip_reservas.payload_detalhe),
                        ingested_at        = NOW();
                    """,
                    [
                        (
                            r["resort"],
                            r["resv_name_id"],
                            r["numero_reserva"],
                            r["primary_profile_id"],
                            r["status_reserva"],
                            r["data_compra"],
                            r["data_checkin"],
                            r["data_checkout"],
                            r["room_nights"],
                            r["valor_reserva"],
                            r["tarifa_utilizada"],
                            r["canal_compra"],
                            r["qtd_adultos"],
                            r["qtd_criancas"],
                            r["last_modify_ts"],
                            Jsonb(r["payload_resumo"]) if r.get("payload_resumo") else None,
                            Jsonb(r["payload_detalhe"]) if r.get("payload_detalhe") else None,
                        )
                        for r in rows
                    ],
                )
            conn.commit()
        return len(rows)

    def upsert_staging_profiles(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO crm_staging.stg_ohip_perfis (
                        profile_id, cpf_bruto, cpf_normalizado, cpf_formatado, cpf_valido,
                        nome_completo, email, sexo, data_nascimento, estado_civil,
                        nacionalidade, cidade, estado, pais, last_modify_ts, payload_json, ingested_at
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, NOW()
                    )
                    ON CONFLICT (profile_id) DO UPDATE SET
                        cpf_bruto       = EXCLUDED.cpf_bruto,
                        cpf_normalizado = EXCLUDED.cpf_normalizado,
                        cpf_formatado   = EXCLUDED.cpf_formatado,
                        cpf_valido      = EXCLUDED.cpf_valido,
                        nome_completo   = EXCLUDED.nome_completo,
                        email           = EXCLUDED.email,
                        sexo            = EXCLUDED.sexo,
                        data_nascimento = EXCLUDED.data_nascimento,
                        estado_civil    = EXCLUDED.estado_civil,
                        nacionalidade   = EXCLUDED.nacionalidade,
                        cidade          = EXCLUDED.cidade,
                        estado          = EXCLUDED.estado,
                        pais            = EXCLUDED.pais,
                        last_modify_ts  = EXCLUDED.last_modify_ts,
                        payload_json    = EXCLUDED.payload_json,
                        ingested_at     = NOW();
                    """,
                    [
                        (
                            p["profile_id"],
                            p["cpf_bruto"],
                            p["cpf_normalizado"],
                            p["cpf_formatado"],
                            p["cpf_valido"],
                            p["nome_completo"],
                            p["email"],
                            p["sexo"],
                            p["data_nascimento"],
                            p["estado_civil"],
                            p["nacionalidade"],
                            p["cidade"],
                            p["estado"],
                            p["pais"],
                            p["last_modify_ts"],
                            Jsonb(p["payload_json"]) if p.get("payload_json") else None,
                        )
                        for p in rows
                    ],
                )
            conn.commit()
        return len(rows)

    def upsert_staging_transactions(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO crm_staging.stg_ohip_transacoes (
                        resort, resv_name_id, posting_key, origem_lancamento,
                        trx_code, package_code, revenue_group, descricao,
                        valor_lancamento, data_lancamento, payload_json, ingested_at
                    ) VALUES (
                        %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s, NOW()
                    )
                    ON CONFLICT (resort, resv_name_id, posting_key) DO UPDATE SET
                        trx_code         = EXCLUDED.trx_code,
                        package_code     = EXCLUDED.package_code,
                        revenue_group    = EXCLUDED.revenue_group,
                        descricao        = EXCLUDED.descricao,
                        valor_lancamento = EXCLUDED.valor_lancamento,
                        data_lancamento  = EXCLUDED.data_lancamento,
                        payload_json     = EXCLUDED.payload_json,
                        ingested_at      = NOW();
                    """,
                    [
                        (
                            t["resort"],
                            t["resv_name_id"],
                            t["posting_key"],
                            t["origem_lancamento"],
                            t["trx_code"],
                            t["package_code"],
                            t["revenue_group"],
                            t["descricao"],
                            t["valor_lancamento"],
                            t["data_lancamento"],
                            Jsonb(t["payload_json"]) if t.get("payload_json") else None,
                        )
                        for t in rows
                    ],
                )
            conn.commit()
        return len(rows)

    # -------------------------------------------------------------------------
    # Transformação Staging -> DW (crm_opera)
    # -------------------------------------------------------------------------
    def transform_staging_to_dw(self) -> dict[str, int]:
        transform_sql = (SQL_DIR / "03_transform_staging_to_dw.sql").read_text(encoding="utf-8")
        with self.connect() as conn:
            with conn.cursor() as cur:
                logger.info("Executando consolidação SQL (crm_staging -> crm_opera)...")
                cur.execute(transform_sql)
                cur.execute("SELECT COUNT(*) AS total FROM crm_opera.dim_hospede_cpf;")
                dim_count = int((cur.fetchone() or {}).get("total", 0))
                cur.execute("SELECT COUNT(*) AS total FROM crm_opera.fato_reserva_consumo;")
                fato_count = int((cur.fetchone() or {}).get("total", 0))
            conn.commit()

        logger.info(
            "Consolidação DW concluída: dim_hospede_cpf=%d CPFs únicos | fato_reserva_consumo=%d reservas.",
            dim_count,
            fato_count,
        )
        return {"dim_hospede_cpf": dim_count, "fato_reserva_consumo": fato_count}
