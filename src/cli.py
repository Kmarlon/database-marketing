from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import date

from src.config import get_settings
from src.db import DatabaseRepository
from src.ohip_client import OHIPClient
from src.pipeline import CarmelETLPipeline


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="carmel-etl",
        description="CLI de Operação do ETL OHIP -> PostgreSQL (Carmel Hotéis)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. init-db
    sub.add_parser("init-db", help="Cria schemas/tabelas/views no PostgreSQL e sincroniza mappings.yaml")

    # 2. sync-mappings
    sub.add_parser("sync-mappings", help="Sincroniza config/mappings.yaml para cfg_resorts e cfg_mapeamento_consumo")

    # 3. test-ohip
    p_test = sub.add_parser("test-ohip", help="Valida autenticação OAuth2 no OHIP")
    p_test.add_argument("--resort", help="Opcional: testa chamada leve de listagem em um resort específico")

    # 4. run-incremental
    p_inc = sub.add_parser("run-incremental", help="Executa carga incremental imediata + atualização do DW")
    p_inc.add_argument("--resort", help="Filtra apenas um resort_code específico (ex: MAGNA)")

    # 5. backfill
    p_bf = sub.add_parser("backfill", help="Executa carga histórica fatiada por janelas de chegada")
    p_bf.add_argument("--start-date", required=True, help="Data inicial YYYY-MM-DD (ex: 2023-01-01)")
    p_bf.add_argument("--end-date", required=True, help="Data final YYYY-MM-DD (ex: 2026-12-31)")
    p_bf.add_argument("--resort", help="Filtra apenas um resort_code específico (ex: CUMBUCO)")

    # 6. rebuild-dw
    sub.add_parser(
        "rebuild-dw",
        help="Reprocessa apenas a transformação SQL (crm_staging -> crm_opera) sem consultar o OHIP",
    )

    args = parser.parse_args()
    settings = get_settings()
    setup_logging(settings.log_level)

    repo = DatabaseRepository(settings)
    pipeline = CarmelETLPipeline(settings)

    if args.command == "init-db":
        repo.init_schema()
        repo.sync_mappings_from_yaml()
        print("Banco inicializado e mapeamentos aplicados com sucesso.")

    elif args.command == "sync-mappings":
        repo.sync_mappings_from_yaml()

    elif args.command == "test-ohip":
        async def _test() -> None:
            async with OHIPClient(settings) as client:
                token = await client._ensure_token()
                print(f"OAuth2 OK! Token obtido ({len(token)} chars).")
                if args.resort:
                    today = date.today()
                    count = 0
                    async for _ in client.iter_reservations_window(
                        args.resort, start_date=today, end_date=today, search_type="arrival"
                    ):
                        count += 1
                        if count >= 5:
                            break
                    print(f"Consulta de teste no resort {args.resort} OK (amostra lida={count}).")

        asyncio.run(_test())

    elif args.command == "run-incremental":
        result = asyncio.run(pipeline.run_incremental(filter_resort=args.resort))
        print(json.dumps(result, ensure_ascii=False, indent=2))

    elif args.command == "backfill":
        s_date = date.fromisoformat(args.start_date)
        e_date = date.fromisoformat(args.end_date)
        if e_date < s_date:
            parser.error("--end-date deve ser maior ou igual a --start-date")
        result = asyncio.run(
            pipeline.run_backfill(
                start_date=s_date,
                end_date=e_date,
                filter_resort=args.resort,
            )
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))

    elif args.command == "rebuild-dw":
        result = pipeline.rebuild_dw_only()
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
