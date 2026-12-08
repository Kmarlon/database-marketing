from __future__ import annotations

import asyncio
import logging
import signal
import sys
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from src.config import get_settings
from src.db import DatabaseRepository
from src.pipeline import CarmelETLPipeline, touch_heartbeat

logger = logging.getLogger("carmel_etl.scheduler")


async def run_daemon() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    # Silencia o log INFO repetitivo de heartbeat e de cada URL HTTP no painel do Dockge
    logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    logger.info("Iniciando serviço Carmel OHIP ETL (Timezone=%s)...", settings.tz)
    repo = DatabaseRepository(settings)

    # Garante DDL criado no PostgreSQL externo ao subir a stack no Dockge
    repo.init_schema()
    if settings.etl_sync_yaml_on_startup:
        repo.sync_mappings_from_yaml()

    pipeline = CarmelETLPipeline(settings)
    touch_heartbeat(settings)

    tz_info = ZoneInfo(settings.tz)
    scheduler = AsyncIOScheduler(timezone=tz_info)

    async def _scheduled_job() -> None:
        logger.info("Disparando job incremental agendado...")
        try:
            res = await pipeline.run_incremental()
            logger.info("Job incremental finalizado com sucesso: %s", res)
        except Exception:
            logger.exception("Erro na execução do job incremental agendado.")

    # Job principal do ETL (ex: '30 2 * * *' -> 02:30 da manhã)
    cron_trigger = CronTrigger.from_crontab(settings.etl_cron_schedule, timezone=tz_info)
    scheduler.add_job(
        _scheduled_job,
        trigger=cron_trigger,
        id="carmel_ohip_incremental",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )

    # Job leve de heartbeat a cada 60s para o HEALTHCHECK do Docker/Dockge
    scheduler.add_job(
        lambda: touch_heartbeat(settings),
        trigger="interval",
        seconds=60,
        id="container_heartbeat",
    )

    scheduler.start()
    logger.info("Agendador ativo com expressão CRON '%s' (%s).", settings.etl_cron_schedule, settings.tz)

    if settings.etl_backfill_days > 0:
        end_dt = date.today()
        start_dt = end_dt - timedelta(days=settings.etl_backfill_days)
        logger.info(
            "ETL_BACKFILL_DAYS=%d -> Executando backfill histórico (%s até %s)...",
            settings.etl_backfill_days,
            start_dt.isoformat(),
            end_dt.isoformat(),
        )
        try:
            res = await pipeline.run_backfill(start_date=start_dt, end_date=end_dt)
            logger.info("Backfill histórico finalizado com sucesso: %s", res)
        except Exception:
            logger.exception("Erro na execução do backfill histórico.")
    elif settings.etl_run_on_startup:
        logger.info("ETL_RUN_ON_STARTUP=true -> Executando carga incremental inicial...")
        await _scheduled_job()
    else:
        logger.info("Reprocessando camada DW local (crm_staging -> crm_opera) ao iniciar...")
        try:
            dw_totals = repo.transform_staging_to_dw()
            logger.info("Camada DW atualizada no startup: %s", dw_totals)
        except Exception:
            logger.exception("Erro ao reprocessar camada DW no startup.")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            # Em Windows local signal handler assíncrono não é suportado; no container Linux funciona nativamente
            pass

    await stop_event.wait()
    logger.info("Sinal de encerramento recebido. Parando agendador...")
    scheduler.shutdown(wait=False)


if __name__ == "__main__":
    try:
        asyncio.run(run_daemon())
    except KeyboardInterrupt:
        pass
