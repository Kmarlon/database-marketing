from __future__ import annotations

from pathlib import Path
from typing import Optional
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Configurações carregadas via variáveis de ambiente (.env no Dockge)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Banco de Dados PostgreSQL (rede db-net ou URL completa) ---
    database_url: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("DATABASE_URL", "PG_URL"),
    )
    db_host: str = Field(default="postgres", alias="DB_HOST")
    db_port: int = Field(default=5432, alias="DB_PORT")
    db_name: str = Field(default="crm_marketing", alias="DB_NAME")
    db_user: str = Field(default="postgres", alias="DB_USER")
    db_password: str = Field(default="", alias="DB_PASSWORD")
    db_sslmode: str = Field(default="prefer", alias="DB_SSLMODE")

    # --- Credenciais OHIP (compatível com nomes OHIP_GATEWAY / OHIP_SCOPE usados na rede Carmel) ---
    ohip_gateway_url: str = Field(
        default="https://mtce4.oraclehospitality.us-ashburn-1.ocs.oraclecloud.com",
        validation_alias=AliasChoices("OHIP_GATEWAY_URL", "OHIP_GATEWAY", "OHIP_HOST"),
    )
    ohip_client_id: str = Field(default="", alias="OHIP_CLIENT_ID")
    ohip_client_secret: str = Field(default="", alias="OHIP_CLIENT_SECRET")
    ohip_app_key: str = Field(default="", alias="OHIP_APP_KEY")
    ohip_enterprise_id: Optional[str] = Field(default=None, alias="OHIP_ENTERPRISE_ID")
    ohip_auth_scope: str = Field(
        default="urn:opc:hgbu:ws:__myscopes__",
        validation_alias=AliasChoices("OHIP_AUTH_SCOPE", "OHIP_SCOPE"),
    )
    # Alguns ambientes OHIP (SSD) exigem grant_type=password com usuário/senha de integração;
    # ambientes OCIM (recomendado Oracle) utilizam client_credentials.
    ohip_grant_type: str = Field(default="client_credentials", alias="OHIP_GRANT_TYPE")
    ohip_username: Optional[str] = Field(default=None, alias="OHIP_USERNAME")
    ohip_password: Optional[str] = Field(default=None, alias="OHIP_PASSWORD")

    # --- Proteção da Produção / Throttling OHIP ---
    ohip_max_concurrency: int = Field(default=3, alias="OHIP_MAX_CONCURRENCY")
    ohip_page_limit: int = Field(default=100, alias="OHIP_PAGE_LIMIT")
    ohip_request_timeout_sec: float = Field(default=45.0, alias="OHIP_REQUEST_TIMEOUT_SEC")
    ohip_min_interval_ms: int = Field(default=150, alias="OHIP_MIN_INTERVAL_MS")
    ohip_max_retries: int = Field(default=5, alias="OHIP_MAX_RETRIES")
    ohip_fetch_reservation_detail: bool = Field(
        default=True, alias="OHIP_FETCH_RESERVATION_DETAIL"
    )
    ohip_fetch_folios: bool = Field(default=True, alias="OHIP_FETCH_FOLIOS")
    ohip_fetch_check_details: bool = Field(default=True, alias="OHIP_FETCH_CHECK_DETAILS")
    excluded_room_types: str = Field(default="PM", alias="EXCLUDED_ROOM_TYPES")

    @property
    def excluded_room_types_set(self) -> set[str]:
        return {t.strip().upper() for t in self.excluded_room_types.split(",") if t.strip()}

    # --- Agendamento e Operação no Container (Dockge) ---
    tz: str = Field(default="America/Fortaleza", alias="TZ")
    etl_cron_schedule: str = Field(default="30 2 * * *", alias="ETL_CRON_SCHEDULE")
    etl_run_on_startup: bool = Field(default=False, alias="ETL_RUN_ON_STARTUP")
    etl_backfill_days: int = Field(default=0, alias="ETL_BACKFILL_DAYS")
    etl_sync_yaml_on_startup: bool = Field(default=True, alias="ETL_SYNC_YAML_ON_STARTUP")
    etl_backfill_chunk_days: int = Field(default=15, alias="ETL_BACKFILL_CHUNK_DAYS")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    mappings_file: Path = Field(
        default=BASE_DIR / "config" / "mappings.yaml",
        alias="MAPPINGS_FILE",
    )
    heartbeat_file: Path = Field(
        default=Path("/tmp/etl_heartbeat"),
        alias="HEARTBEAT_FILE",
    )

    # --- Carmel Inteligência CRM (Copilot API + Gemini + Controle por E-mail) ---
    copilot_api_key: str = Field(default="", alias="COPILOT_API_KEY")
    copilot_gemini_api_key: str = Field(
        default="",
        validation_alias=AliasChoices("COPILOT_GEMINI_API_KEY", "GEMINI_API_KEY"),
    )
    copilot_gemini_model: str = Field(
        default="gemini-2.5-flash",
        alias="COPILOT_GEMINI_MODEL",
    )
    copilot_db_url: Optional[str] = Field(default=None, alias="COPILOT_DB_URL")
    copilot_db_user: str = Field(default="copilot_ro", alias="COPILOT_DB_USER")
    copilot_db_password: str = Field(default="", alias="COPILOT_DB_PASSWORD")
    copilot_allowed_domains: str = Field(default="", alias="COPILOT_ALLOWED_DOMAINS")
    copilot_allowed_emails: str = Field(default="", alias="COPILOT_ALLOWED_EMAILS")
    copilot_pii_emails: str = Field(default="", alias="COPILOT_PII_EMAILS")
    copilot_max_rows: int = Field(default=200, alias="COPILOT_MAX_ROWS")
    copilot_statement_timeout_ms: int = Field(default=8000, alias="COPILOT_STATEMENT_TIMEOUT_MS")

    @property
    def copilot_allowed_domains_set(self) -> set[str]:
        return {
            d.strip().lower().lstrip("@")
            for d in self.copilot_allowed_domains.split(",")
            if d.strip()
        }

    @property
    def copilot_allowed_emails_set(self) -> set[str]:
        return {e.strip().lower() for e in self.copilot_allowed_emails.split(",") if e.strip()}

    @property
    def copilot_pii_emails_set(self) -> set[str]:
        return {e.strip().lower() for e in self.copilot_pii_emails.split(",") if e.strip()}

    @property
    def copilot_pg_conninfo(self) -> str:
        """Conexão somente-leitura (`copilot_ro`) com trava física no Postgres."""
        if self.copilot_db_url:
            return self.copilot_db_url
        if self.copilot_db_password:
            return (
                f"host={self.db_host} "
                f"port={self.db_port} "
                f"dbname={self.db_name} "
                f"user={self.copilot_db_user} "
                f"password={self.copilot_db_password} "
                f"sslmode={self.db_sslmode}"
            )
        # Fallback seguro caso copilot_ro ainda não tenha sido configurado:
        # ainda assim a API força SET TRANSACTION READ ONLY + statement_timeout.
        return self.pg_conninfo

    @property
    def pg_conninfo(self) -> str:
        if self.database_url:
            return self.database_url
        return (
            f"host={self.db_host} "
            f"port={self.db_port} "
            f"dbname={self.db_name} "
            f"user={self.db_user} "
            f"password={self.db_password} "
            f"sslmode={self.db_sslmode}"
        )


def get_settings() -> Settings:
    return Settings()
