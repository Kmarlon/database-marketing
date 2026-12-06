-- ============================================================================
-- 01_staging_and_config.sql
-- Camada de Staging, Controle Incremental (Watermark/Logs) e Configuração De-Para
-- Projeto: CRM & Inteligência Comercial — Carmel Hotéis (Integração OHIP)
-- ============================================================================

CREATE SCHEMA IF NOT EXISTS crm_staging;
CREATE SCHEMA IF NOT EXISTS crm_opera;

-- ----------------------------------------------------------------------------
-- 1. Controle de Execuções e Watermark Incremental
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS crm_staging.etl_execucao_log (
    run_id              UUID PRIMARY KEY,
    modo_execucao       VARCHAR(30) NOT NULL, -- 'INCREMENTAL', 'BACKFILL', 'REBUILD_DW'
    iniciado_em         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finalizado_em       TIMESTAMPTZ,
    status              VARCHAR(20) NOT NULL DEFAULT 'RUNNING', -- 'RUNNING', 'SUCCESS', 'PARTIAL', 'FAILED'
    resorts_processados TEXT,
    reservas_extraidas  INTEGER NOT NULL DEFAULT 0,
    perfis_extraidos    INTEGER NOT NULL DEFAULT 0,
    transacoes_extraidas INTEGER NOT NULL DEFAULT 0,
    mensagem_erro       TEXT,
    detalhes_json       JSONB
);

CREATE TABLE IF NOT EXISTS crm_staging.etl_watermark (
    resort              VARCHAR(20) NOT NULL,
    entidade            VARCHAR(40) NOT NULL, -- 'RESERVATIONS', 'PROFILES', 'FOLIOS'
    ultimo_timestamp    TIMESTAMPTZ NOT NULL,
    atualizado_em       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (resort, entidade)
);

-- ----------------------------------------------------------------------------
-- 2. Tabelas Brutas (Staging) com Payload JSONB do OHIP
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS crm_staging.stg_ohip_reservas (
    resort              VARCHAR(20) NOT NULL,
    resv_name_id        BIGINT NOT NULL,
    numero_reserva      VARCHAR(50),
    primary_profile_id  VARCHAR(40),
    status_reserva      VARCHAR(40),
    data_compra         DATE,
    data_checkin        DATE,
    data_checkout       DATE,
    room_nights         INTEGER,
    valor_reserva       NUMERIC(14, 2),
    tarifa_utilizada    VARCHAR(50),
    canal_compra        VARCHAR(80),
    qtd_adultos         INTEGER,
    qtd_criancas        INTEGER,
    last_modify_ts      TIMESTAMPTZ,
    is_pseudo_room      BOOLEAN NOT NULL DEFAULT FALSE,
    payload_resumo      JSONB,
    payload_detalhe     JSONB,
    ingested_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (resort, resv_name_id)
);

ALTER TABLE crm_staging.stg_ohip_reservas
    ADD COLUMN IF NOT EXISTS is_pseudo_room BOOLEAN NOT NULL DEFAULT FALSE;

CREATE INDEX IF NOT EXISTS idx_stg_resv_profile
    ON crm_staging.stg_ohip_reservas (primary_profile_id);

CREATE INDEX IF NOT EXISTS idx_stg_resv_ingested
    ON crm_staging.stg_ohip_reservas (ingested_at);

CREATE TABLE IF NOT EXISTS crm_staging.stg_ohip_perfis (
    profile_id          VARCHAR(40) PRIMARY KEY,
    cpf_bruto           VARCHAR(40),
    cpf_normalizado     VARCHAR(14),
    cpf_formatado       VARCHAR(20),
    cpf_valido          BOOLEAN NOT NULL DEFAULT FALSE,
    nome_completo       TEXT,
    email               TEXT,
    sexo                VARCHAR(20),
    data_nascimento     DATE,
    estado_civil        VARCHAR(50),
    nacionalidade       VARCHAR(60),
    cidade              VARCHAR(100),
    estado              VARCHAR(60),
    pais                VARCHAR(60),
    last_modify_ts      TIMESTAMPTZ,
    payload_json        JSONB,
    ingested_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_stg_perfis_cpf
    ON crm_staging.stg_ohip_perfis (cpf_normalizado)
    WHERE cpf_valido = TRUE;

CREATE TABLE IF NOT EXISTS crm_staging.stg_ohip_transacoes (
    resort              VARCHAR(20) NOT NULL,
    resv_name_id        BIGINT NOT NULL,
    posting_key         VARCHAR(120) NOT NULL, -- ID único da transação no fólio ou pacote na reserva
    origem_lancamento   VARCHAR(20) NOT NULL,  -- 'FOLIO' ou 'PACKAGE'
    trx_code            VARCHAR(40),
    package_code        VARCHAR(40),
    revenue_group       VARCHAR(40),
    descricao           TEXT,
    valor_lancamento    NUMERIC(14, 2),
    data_lancamento     DATE,
    payload_json        JSONB,
    ingested_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (resort, resv_name_id, posting_key)
);

CREATE INDEX IF NOT EXISTS idx_stg_trx_resv
    ON crm_staging.stg_ohip_transacoes (resort, resv_name_id);

-- Detalhes dos Checks do Simphony POS gravados no OPERA Cloud (GET /csh/v1/hotels/{hotelId}/check/{checkNo})
CREATE TABLE IF NOT EXISTS crm_staging.stg_ohip_check_details (
    resort              VARCHAR(20) NOT NULL,
    check_no            VARCHAR(80) NOT NULL,
    resv_name_id        BIGINT,
    check_date          DATE,
    check_text          TEXT,
    tem_imagem          BOOLEAN NOT NULL DEFAULT FALSE,
    payload_json        JSONB,
    ingested_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (resort, check_no)
);

CREATE INDEX IF NOT EXISTS idx_stg_checks_resv
    ON crm_staging.stg_ohip_check_details (resort, resv_name_id);

-- ----------------------------------------------------------------------------
-- 3. Tabelas de Configuração e De-Para (Editáveis via Banco ou YAML)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS crm_opera.cfg_resorts (
    resort_code             VARCHAR(20) PRIMARY KEY, -- Código x-hotelid no OHIP
    nome_exibicao           VARCHAR(100) NOT NULL,   -- Ex: 'Carmel Cumbuco', 'Magna Praia'
    destino_exibicao        VARCHAR(100) NOT NULL,   -- Ex: 'Cumbuco - CE', 'Fortaleza - CE'
    ativo                   BOOLEAN NOT NULL DEFAULT TRUE,
    usar_async_api          BOOLEAN NOT NULL DEFAULT FALSE,
    janela_lookback_dias    INTEGER NOT NULL DEFAULT 3,
    janela_lookahead_dias   INTEGER NOT NULL DEFAULT 365,
    atualizado_em           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS crm_opera.cfg_mapeamento_consumo (
    id                      BIGSERIAL PRIMARY KEY,
    resort_code             VARCHAR(20) NOT NULL DEFAULT '*', -- '*' aplica a todos os resorts da rede
    tipo_regra              VARCHAR(20) NOT NULL, -- 'TRX_CODE', 'PACKAGE_CODE', 'REVENUE_GROUP', 'KEYWORD_DESC'
    valor_regra             VARCHAR(100) NOT NULL,
    categoria_crm           VARCHAR(30) NOT NULL, -- 'SPA', 'RESTAURANTE', 'ESCOLA_KITE', 'EXP_GASTRONOMICA', 'EXP_ADICIONAL'
    marcar_exp_adicional    BOOLEAN NOT NULL DEFAULT FALSE,
    nome_experiencia        VARCHAR(150),         -- Nome amigável concatenado em experiencias_adicionais_contratadas
    ignorar_estorno_zero    BOOLEAN NOT NULL DEFAULT TRUE,
    ativo                   BOOLEAN NOT NULL DEFAULT TRUE,
    atualizado_em           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_cfg_mapeamento UNIQUE (resort_code, tipo_regra, valor_regra, categoria_crm)
);

CREATE TABLE IF NOT EXISTS crm_opera.cfg_status_reserva (
    status_opera            VARCHAR(40) PRIMARY KEY,
    contabilizar_reserva    BOOLEAN NOT NULL DEFAULT TRUE,
    contabilizar_checkout   BOOLEAN NOT NULL DEFAULT FALSE,
    contabilizar_abandonada BOOLEAN NOT NULL DEFAULT FALSE,
    descricao_pt            VARCHAR(80)
);

-- Carga padrão de status do OPERA Cloud (idempotente)
INSERT INTO crm_opera.cfg_status_reserva (
    status_opera, contabilizar_reserva, contabilizar_checkout, contabilizar_abandonada, descricao_pt
) VALUES
    ('CHECKED OUT', TRUE,  TRUE,  FALSE, 'Check-out realizado'),
    ('CHECKED IN',  TRUE,  FALSE, FALSE, 'Em estadia (In-House)'),
    ('IN HOUSE',    TRUE,  FALSE, FALSE, 'Em estadia (In-House)'),
    ('RESERVED',    TRUE,  FALSE, FALSE, 'Reserva confirmada'),
    ('DUE IN',      TRUE,  FALSE, FALSE, 'Previsão de chegada'),
    ('DUE OUT',     TRUE,  FALSE, FALSE, 'Previsão de saída'),
    ('CANCELLED',   TRUE,  FALSE, TRUE,  'Cancelada'),
    ('CANCELED',    TRUE,  FALSE, TRUE,  'Cancelada'),
    ('NO SHOW',     TRUE,  FALSE, TRUE,  'Não compareceu (No-Show)'),
    ('WAITLIST',    FALSE, FALSE, TRUE,  'Lista de espera abandonada')
ON CONFLICT (status_opera) DO NOTHING;
