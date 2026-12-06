-- ============================================================================
-- 02_dw_and_views.sql
-- Camada Analítica (DW) e Views Consolidadas dos 5 Chamados Verdanadesk
-- Mantém 100% de compatibilidade com o DDL oficial da Especificação Consolidada
-- ============================================================================

CREATE SCHEMA IF NOT EXISTS crm_opera;

CREATE TABLE IF NOT EXISTS crm_opera.dim_hospede_cpf (
    cpf_normalizado                 VARCHAR(14) PRIMARY KEY,
    cpf_formatado                   VARCHAR(20),
    nome_completo                   TEXT,
    email                           TEXT,
    sexo                            VARCHAR(20),
    idade                           INTEGER,
    faixa_etaria                    VARCHAR(20),
    estado_civil                    VARCHAR(50),
    nacionalidade                   VARCHAR(60),
    cidade                          VARCHAR(100),
    estado                          VARCHAR(60),
    pais                            VARCHAR(60),
    qtd_reservas_cpf                INTEGER NOT NULL DEFAULT 0,
    qtd_checkouts_cpf               INTEGER NOT NULL DEFAULT 0,
    hospede_recorrente_gt2          VARCHAR(3) NOT NULL DEFAULT 'Não',
    qtd_reservas_abandonadas_cpf    INTEGER NOT NULL DEFAULT 0,
    resorts_hospedados              TEXT,
    atualizado_em                   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS crm_opera.fato_reserva_consumo (
    resort                                  VARCHAR(20) NOT NULL,
    resv_name_id                            BIGINT NOT NULL,
    numero_reserva                          VARCHAR(50) NOT NULL,
    cpf_normalizado                         VARCHAR(14),
    status_reserva                          VARCHAR(30),
    data_compra                             DATE,
    data_checkin                            DATE,
    data_checkout                           DATE,
    antecedencia_compra_dias                INTEGER,
    room_nights                             INTEGER,
    valor_reserva                           NUMERIC(14, 2),
    tarifa_utilizada                        VARCHAR(50),
    canal_compra                            VARCHAR(80),
    qtd_adultos                             INTEGER,
    qtd_criancas                            INTEGER,
    utilizou_spa                            VARCHAR(3) NOT NULL DEFAULT 'Não',
    utilizou_restaurante                    VARCHAR(3) NOT NULL DEFAULT 'Não',
    utilizou_escola_kite                    VARCHAR(3) NOT NULL DEFAULT 'Não',
    utilizou_exp_gastronomicas              VARCHAR(3) NOT NULL DEFAULT 'Não',
    teve_exp_adicionais                     VARCHAR(3) NOT NULL DEFAULT 'Não',
    experiencias_adicionais_contratadas     TEXT,
    atualizado_em                           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT pk_fato_reserva_consumo PRIMARY KEY (resort, resv_name_id)
);

CREATE INDEX IF NOT EXISTS idx_fato_resv_cpf
    ON crm_opera.fato_reserva_consumo (cpf_normalizado);

CREATE INDEX IF NOT EXISTS idx_fato_resv_estadia
    ON crm_opera.fato_reserva_consumo (data_checkin, data_checkout);

CREATE INDEX IF NOT EXISTS idx_fato_resv_compra
    ON crm_opera.fato_reserva_consumo (data_compra);

-- ----------------------------------------------------------------------------
-- View Principal 360 (conforme Especificação Consolidada)
-- ----------------------------------------------------------------------------
CREATE OR REPLACE VIEW crm_opera.vw_crm_hospede_360 AS
SELECT
    COALESCE(d.nome_completo, '')               AS nome_completo,
    COALESCE(d.cpf_formatado, f.cpf_normalizado) AS cpf,
    d.email,
    d.sexo,
    d.idade,
    d.faixa_etaria,
    d.estado_civil,
    d.nacionalidade,
    d.cidade,
    d.estado,
    d.pais,
    f.numero_reserva,
    f.resort                                    AS unidade_resort,
    f.status_reserva,
    f.data_compra,
    f.data_checkin,
    f.data_checkout,
    f.antecedencia_compra_dias,
    f.room_nights,
    f.valor_reserva,
    f.tarifa_utilizada,
    f.canal_compra,
    f.qtd_adultos,
    f.qtd_criancas,
    COALESCE(d.qtd_reservas_cpf, 0)             AS qtd_reservas_cpf,
    COALESCE(d.qtd_checkouts_cpf, 0)            AS qtd_checkouts_cpf,
    COALESCE(d.hospede_recorrente_gt2, 'Não')   AS hospede_recorrente_gt2,
    COALESCE(d.qtd_reservas_abandonadas_cpf, 0) AS qtd_reservas_abandonadas_cpf,
    d.resorts_hospedados,
    f.utilizou_spa,
    f.utilizou_restaurante,
    f.utilizou_escola_kite,
    f.utilizou_exp_gastronomicas,
    f.teve_exp_adicionais,
    f.experiencias_adicionais_contratadas
FROM crm_opera.fato_reserva_consumo f
INNER JOIN crm_opera.dim_hospede_cpf d
    ON d.cpf_normalizado = f.cpf_normalizado;

-- ----------------------------------------------------------------------------
-- Views Dedicadas por Chamado (Verdanadesk) para Consumo Direto em BI / CRM
-- ----------------------------------------------------------------------------

-- #16651 — Relatório - Dados Demográficos do Hóspede
CREATE OR REPLACE VIEW crm_opera.vw_rel_16651_demografico AS
SELECT
    unidade_resort,
    nome_completo,
    email,
    cpf,
    numero_reserva,
    valor_reserva,
    data_checkin,
    data_checkout,
    data_compra,
    sexo,
    faixa_etaria,
    estado_civil,
    cidade,
    estado,
    pais,
    status_reserva
FROM crm_opera.vw_crm_hospede_360;

-- #16652 — Relatório - Comportamento de Compra
CREATE OR REPLACE VIEW crm_opera.vw_rel_16652_comportamento_compra AS
SELECT
    unidade_resort,
    nome_completo,
    email,
    cpf,
    numero_reserva,
    valor_reserva,
    data_checkin,
    data_checkout,
    data_compra,
    canal_compra,
    antecedencia_compra_dias,
    room_nights,
    tarifa_utilizada,
    qtd_adultos,
    qtd_criancas,
    status_reserva
FROM crm_opera.vw_crm_hospede_360;

-- #16653 — Relatório - Histórico de Compras e Estadia
-- Nota: para filtro dinâmico por período de estadia no BI, utilize a view base vw_crm_hospede_360;
-- esta view apresenta a visão consolidada por CPF e as datas min/max de estadia para corte rápido.
CREATE OR REPLACE VIEW crm_opera.vw_rel_16653_historico_estadia AS
SELECT
    d.nome_completo                             AS nome,
    COALESCE(d.cpf_formatado, d.cpf_normalizado) AS cpf,
    d.email,
    d.sexo,
    d.idade,
    d.nacionalidade,
    d.qtd_reservas_cpf,
    d.qtd_checkouts_cpf,
    d.qtd_reservas_abandonadas_cpf,
    d.resorts_hospedados,
    MIN(f.data_checkin)                         AS primeira_estadia_checkin,
    MAX(f.data_checkout)                        AS ultima_estadia_checkout
FROM crm_opera.dim_hospede_cpf d
LEFT JOIN crm_opera.fato_reserva_consumo f
    ON f.cpf_normalizado = d.cpf_normalizado
GROUP BY
    d.cpf_normalizado,
    d.cpf_formatado,
    d.nome_completo,
    d.email,
    d.sexo,
    d.idade,
    d.nacionalidade,
    d.qtd_reservas_cpf,
    d.qtd_checkouts_cpf,
    d.qtd_reservas_abandonadas_cpf,
    d.resorts_hospedados;

-- #16655 — Relatório - Hóspedes Recorrentes (Qtd. Check-outs por CPF > 2)
CREATE OR REPLACE VIEW crm_opera.vw_rel_16655_hospedes_recorrentes AS
SELECT
    d.nome_completo                             AS nome,
    COALESCE(d.cpf_formatado, d.cpf_normalizado) AS cpf,
    d.email,
    d.qtd_checkouts_cpf,
    d.resorts_hospedados                        AS destinos_hospedados,
    MIN(f.data_checkin)                         AS primeira_estadia_checkin,
    MAX(f.data_checkout)                        AS ultima_estadia_checkout
FROM crm_opera.dim_hospede_cpf d
LEFT JOIN crm_opera.fato_reserva_consumo f
    ON f.cpf_normalizado = d.cpf_normalizado
WHERE d.qtd_checkouts_cpf > 2
GROUP BY
    d.cpf_normalizado,
    d.cpf_formatado,
    d.nome_completo,
    d.email,
    d.qtd_checkouts_cpf,
    d.resorts_hospedados;

-- #16657 — Relatório - Experiência e Consumo no Resort
CREATE OR REPLACE VIEW crm_opera.vw_rel_16657_experiencia_consumo AS
SELECT
    unidade_resort,
    nome_completo                               AS nome,
    cpf,
    email,
    numero_reserva,
    data_compra                                 AS data_reserva,
    data_checkin,
    data_checkout,
    utilizou_spa,
    utilizou_restaurante,
    utilizou_escola_kite,
    utilizou_exp_gastronomicas,
    teve_exp_adicionais,
    experiencias_adicionais_contratadas,
    status_reserva
FROM crm_opera.vw_crm_hospede_360;

-- Preferências Alimentares e Bebidas — Comandas/Checks do Simphony vinculadas ao Hóspede
CREATE OR REPLACE VIEW crm_opera.vw_consumo_simphony_checks AS
SELECT
    c.resort                                     AS unidade_resort,
    COALESCE(d.nome_completo, '')                AS nome_completo,
    COALESCE(d.cpf_formatado, f.cpf_normalizado) AS cpf,
    d.email,
    f.numero_reserva,
    f.data_checkin,
    f.data_checkout,
    c.check_no,
    c.check_date,
    c.check_text,
    c.tem_imagem,
    c.ingested_at
FROM crm_staging.stg_ohip_check_details c
INNER JOIN crm_opera.fato_reserva_consumo f
    ON f.resort = c.resort
   AND f.resv_name_id = c.resv_name_id
INNER JOIN crm_opera.dim_hospede_cpf d
    ON d.cpf_normalizado = f.cpf_normalizado;

-- Tabela estruturada de itens (pratos e bebidas) extraídos dos checks do Simphony
CREATE TABLE IF NOT EXISTS crm_opera.fato_consumo_simphony_itens (
    resort              VARCHAR(20) NOT NULL,
    check_no            VARCHAR(80) NOT NULL,
    linha_no            INTEGER NOT NULL,
    resv_name_id        BIGINT,
    cpf_normalizado     VARCHAR(14),
    data_consumo        DATE,
    quantidade          INTEGER NOT NULL DEFAULT 1,
    item_nome           TEXT NOT NULL,
    valor_item          NUMERIC(14, 2),
    atualizado_em       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (resort, check_no, linha_no)
);

CREATE INDEX IF NOT EXISTS idx_fato_simphony_cpf
    ON crm_opera.fato_consumo_simphony_itens (cpf_normalizado);

CREATE INDEX IF NOT EXISTS idx_fato_simphony_item
    ON crm_opera.fato_consumo_simphony_itens (item_nome);

-- View de Preferências Alimentares e de Bebidas por Hóspede (CPF)
CREATE OR REPLACE VIEW crm_opera.vw_preferencias_ab_hospede AS
SELECT
    COALESCE(d.nome_completo, '')                 AS nome_completo,
    COALESCE(d.cpf_formatado, i.cpf_normalizado)  AS cpf,
    d.email,
    i.resort                                      AS unidade_resort,
    i.item_nome,
    SUM(i.quantidade)::INTEGER                    AS qtd_total_consumida,
    COUNT(DISTINCT i.check_no)::INTEGER           AS qtd_comandas,
    COALESCE(SUM(i.valor_item), 0)::NUMERIC(14,2) AS valor_total_consumido,
    MAX(i.data_consumo)                           AS ultimo_consumo
FROM crm_opera.fato_consumo_simphony_itens i
INNER JOIN crm_opera.dim_hospede_cpf d
    ON d.cpf_normalizado = i.cpf_normalizado
GROUP BY
    d.nome_completo,
    d.cpf_formatado,
    i.cpf_normalizado,
    d.email,
    i.resort,
    i.item_nome;
