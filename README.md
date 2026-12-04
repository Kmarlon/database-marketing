# Carmel Hotéis — ETL OHIP -> PostgreSQL (CRM & Inteligência Comercial)

Serviço containerizado em **Python 3.12** projetado para rodar no **Dockge**, extraindo dados do **OPERA Cloud** via **OHIP (Oracle Hospitality Integration Platform)** sem sobrecarregar o ambiente transacional de produção e alimentando a base analítica em **PostgreSQL** que consolida os 5 chamados do Verdanadesk (`#16651`, `#16652`, `#16653`, `#16655` e `#16657`).

---

## 1. Arquitetura de Dados e Proteção da Produção

```
[OPERA Cloud Produção via OHIP]
  ├── rsv/v1 & rsvAsync/v1 (Reservas, Tarifas, Canais e Pacotes/Add-ons)
  ├── crm/v1               (Perfis, Dados Demográficos, Endereços e CPF)
  └── csh/v1               (Fólios e Lançamentos de Consumo Interno)
          │
          ▼  (OAuth2 auto-refresh + Semáforo de Concorrência + Retry 429/Backoff + Cache 24h)
[Container: carmel-ohip-etl no Dockge]
          │
          ▼
[PostgreSQL Externo]
  ├── Schema crm_staging (Auditoria JSONB bruta, logs de execução e watermarks)
  │     ├── stg_ohip_reservas
  │     ├── stg_ohip_perfis
  │     ├── stg_ohip_transacoes
  │     ├── etl_execucao_log
  │     └── etl_watermark
  │
  └── Schema crm_opera   (Camada Analítica / DW + Configurações + Views BI)
        ├── cfg_resorts             (Unidades ativas e janelas)
        ├── cfg_mapeamento_consumo  (De-para TrxCode / Package / Grupo -> SPA, Kite, etc.)
        ├── cfg_status_reserva      (Regras de check-out vs. abandonadas)
        ├── dim_hospede_cpf         (Golden Record 1 linha por CPF válido + recorrência rede)
        ├── fato_reserva_consumo    (1 linha por reserva/resort + flags de consumo)
        └── Views Prontas:
              ├── vw_crm_hospede_360              (Visão 360 consolidada)
              ├── vw_rel_16651_demografico        (Chamado #16651)
              ├── vw_rel_16652_comportamento_compra (Chamado #16652)
              ├── vw_rel_16653_historico_estadia  (Chamado #16653)
              ├── vw_rel_16655_hospedes_recorrentes (Chamado #16655)
              └── vw_rel_16657_experiencia_consumo (Chamado #16657)
```

### Salvaguardas Operacionais Implementadas
1. **Proteção da Produção no OHIP:** execução padrão na madrugada (`02:30 America/Fortaleza`), semáforo assíncrono (`OHIP_MAX_CONCURRENCY=3`), intervalo mínimo entre chamadas (`OHIP_MIN_INTERVAL_MS=150`) e backoff exponencial respeitando `Retry-After` em `HTTP 429`.
2. **Enriquecimento Inteligente (Delta):** a rotina compara `lastModifyDateTime` da reserva com o registro já salvo em `crm_staging.stg_ohip_reservas` e evita reconsultar detalhes/fólios de reservas inalteradas ou perfis já sincronizados nas últimas 24h.
3. **Validação Algorítmica de CPF & Golden Record:** higieniza pontuação, valida dígitos verificadores e descarta CPFs fictícios (`00000000000`, `99999999999`, etc.), impedindo que cadastros incompletos de balcão colapsam milhares de reservas em um mesmo hóspede. Quando um mesmo CPF possui múltiplos `profile_id` entre resorts, a transformação escolhe o atributo não-nulo mais recente.
4. **Reprocessamento Instantâneo sem OHIP (`rebuild-dw`):** como os payloads originais ficam salvos em `JSONB` no `crm_staging`, qualquer ajuste de regra de negócio em `cfg_mapeamento_consumo` (ex.: novo `TrxCode` de Spa ou Kite) pode ser recalculado em segundos no banco sem realizar novas chamadas à API da Oracle.

---

## 2. Estrutura do Repositório

```text
database-marketing/
├── compose.yaml                     # Stack pronta para o Dockge (apenas container ETL)
├── Dockerfile                       # Imagem Python 3.12-slim não-root com healthcheck
├── .env.example                     # Modelo de variáveis para colar no painel .env do Dockge
├── requirements.txt                 # Dependências enxutas (httpx, psycopg3, pydantic, APScheduler)
├── config/
│   └── mappings.yaml                # Cadastro inicial de resorts e regras de consumo
├── sql/
│   ├── 01_staging_and_config.sql    # DDL de staging, logs e tabelas de configuração
│   ├── 02_dw_and_views.sql          # DDL oficial dim/fato + vw_crm_hospede_360 + 5 views dos chamados
│   └── 03_transform_staging_to_dw.sql # Consolidação SQL idempotente (UPSERT)
└── src/
    ├── config.py                    # Leitura tipada de variáveis de ambiente
    ├── ohip_client.py               # Cliente OAuth2 + REST paginado + Async API (rsvAsync)
    ├── parsers.py                   # Extratores OPERA Cloud + validador de CPF
    ├── db.py                        # Repositório PostgreSQL em lote (psycopg3)
    ├── pipeline.py                  # Orquestração incremental, backfill fatiado e rebuild DW
    ├── scheduler.py                 # Daemon principal com APScheduler + heartbeat
    └── cli.py                       # Comandos operacionais avulsos
```

---

## 3. Como Implantar no Dockge + Deploy Automático (GitHub Actions)

O pipeline em `.github/workflows/docker-publish.yml` executa automaticamente a cada `push` na branch `main`:
1. Roda testes unitários e validação Python.
2. Faz o build e publica a imagem em `ghcr.io/kmarlon/database-marketing:latest`.
3. Conecta via **SSH** no seu servidor do Dockge, faz `docker compose pull` e `docker compose up -d` automaticamente.

### Passo 1 — Criar a Stack uma única vez no Dockge
1. No **Dockge**, clique em **+ Compose** e dê o nome da stack (ex.: `carmel-ohip-etl` — o Dockge cria a pasta `/opt/stacks/carmel-ohip-etl`).
2. Cole o conteúdo do arquivo `compose.yaml` no editor da direita.
3. No painel **.env** do Dockge, cole o conteúdo do `.env.example` e preencha `DB_*` e `OHIP_*`.
4. *(Dica)* Se o PostgreSQL estiver em outra stack Docker no **mesmo servidor**, descomente o bloco `networks:` no `compose.yaml` informando a rede do Postgres.

### Passo 2 — Configurar os Secrets no GitHub para Auto-Deploy via SSH
No repositório GitHub, acesse **Settings → Secrets and variables → Actions → New repository secret** e cadastre:

| Secret | Obrigatório | Exemplo / Descrição |
|---|---|---|
| `DEPLOY_HOST` | Sim | IP público ou domínio do servidor do Dockge (ex.: `200.x.x.x`) |
| `DEPLOY_USER` | Sim | Usuário SSH com permissão no Docker (ex.: `ubuntu` ou `root`) |
| `DEPLOY_SSH_KEY` | Sim* | Chave privada SSH (OpenSSH PEM). *(Recomendado)* |
| `DEPLOY_PASSWORD` | Opcional* | Senha SSH (use apenas se não usar `DEPLOY_SSH_KEY`) |
| `DEPLOY_PORT` | Opcional | Porta SSH (padrão `22` se omitido) |
| `DOCKGE_STACK_DIR` | Opcional | Pasta da stack no Dockge (padrão `/opt/stacks/carmel-ohip-etl`) |

A partir daí, qualquer alteração enviada para a `main` atualiza o container no Dockge automaticamente sem intervenção manual!

---

## 4. Comandos Operacionais (Terminal do Dockge ou SSH)

No Dockge, você pode abrir o terminal do container `carmel-ohip-etl` (ou rodar `docker compose exec carmel-ohip-etl ...` via SSH):

```bash
# 1. Testar credenciais OAuth2 e conectividade com um resort no OHIP
python -m src.cli test-ohip --resort MAGNA

# 2. Inicializar/atualizar schemas SQL e sincronizar config/mappings.yaml manualmente
python -m src.cli init-db

# 3. Rodar uma carga incremental agora (todos os resorts ativos ou apenas um)
python -m src.cli run-incremental
python -m src.cli run-incremental --resort CUMBUCO

# 4. Executar Backfill Histórico inicial (fatiado automaticamente em blocos de 15 dias)
python -m src.cli backfill --start-date 2024-01-01 --end-date 2026-12-04

# 5. Recalcular o DW após alterar regras em cfg_mapeamento_consumo (sem chamar o OHIP!)
python -m src.cli rebuild-dw
```

---

## 5. Como Homologar e Ajustar os Códigos de Consumo (#16657)

Após a primeira carga de teste, consulte no PostgreSQL quais códigos de transação (`trx_code`) e pacotes (`package_code`) reais vieram dos fólios da rede Carmel:

```sql
SELECT
    resort,
    origem_lancamento,
    trx_code,
    package_code,
    revenue_group,
    descricao,
    COUNT(*) AS qtd_ocorrencias
FROM crm_staging.stg_ohip_transacoes
GROUP BY 1, 2, 3, 4, 5, 6
ORDER BY qtd_ocorrencias DESC;
```

Com essa listagem em mãos, cadastre os códigos exatos diretamente na tabela `crm_opera.cfg_mapeamento_consumo` (ou em `config/mappings.yaml`) e rode `python -m src.cli rebuild-dw` para atualizar instantaneamente as colunas `utilizou_spa`, `utilizou_restaurante`, `utilizou_escola_kite`, `utilizou_exp_gastronomicas`, `teve_exp_adicionais` e `experiencias_adicionais_contratadas`.
