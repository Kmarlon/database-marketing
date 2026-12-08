-- ============================================================================
-- 03_transform_staging_to_dw.sql
-- Transformação Idempotente (UPSERT): crm_staging -> crm_opera (DW)
-- Pode ser reexecutada a qualquer momento sem consultar o OHIP novamente.
-- ============================================================================

BEGIN;

-- ----------------------------------------------------------------------------
-- PASSO 0: Marcar e expurgar reservas Posting Master (PM / pseudoRoom) já gravadas
-- ----------------------------------------------------------------------------
UPDATE crm_staging.stg_ohip_reservas r
SET is_pseudo_room = TRUE
WHERE COALESCE(r.is_pseudo_room, FALSE) = FALSE
  AND (
       COALESCE(r.payload_detalhe->'roomStay'->>'pseudoRoom', r.payload_resumo->'roomStay'->>'pseudoRoom') = 'true'
    OR UPPER(COALESCE(r.payload_detalhe->'roomStay'->>'roomType', r.payload_resumo->'roomStay'->>'roomType', '')) = 'PM'
    OR UPPER(COALESCE(r.payload_detalhe->'roomStay'->>'roomTypeCharged', r.payload_resumo->'roomStay'->>'roomTypeCharged', '')) = 'PM'
  );

DELETE FROM crm_opera.fato_reserva_consumo f
USING crm_staging.stg_ohip_reservas r
WHERE f.resort = r.resort
  AND f.resv_name_id = r.resv_name_id
  AND r.is_pseudo_room = TRUE;

-- ----------------------------------------------------------------------------
-- PASSO 0.5: Reprocessar canal_compra (TravelAgent -> Source -> Company -> Group),
--            valor_reserva e qtd_adultos/qtd_criancas a partir dos payloads JSONB
--            já salvos em staging (corrige retroativamente todo o histórico sem OHIP)
-- ----------------------------------------------------------------------------
WITH base_json AS (
    SELECT
        r.resort,
        r.resv_name_id,
        COALESCE(
            r.room_nights,
            CASE
                WHEN r.data_checkin IS NOT NULL AND r.data_checkout IS NOT NULL
                THEN GREATEST(0, (r.data_checkout - r.data_checkin))
                ELSE 0
            END
        ) AS noites,
        r.payload_resumo,
        r.payload_detalhe,
        -- Extrai perfil comercial prioritário de attachedProfiles (TravelAgent > Source > Company > Group)
        (
            SELECT NULLIF(TRIM(p->>'name'), '')
            FROM JSONB_ARRAY_ELEMENTS(
                CASE
                    WHEN JSONB_TYPEOF(r.payload_resumo->'attachedProfiles') = 'array'
                        THEN r.payload_resumo->'attachedProfiles'
                    WHEN JSONB_TYPEOF(r.payload_resumo->'attachedProfiles'->'attachedProfile') = 'array'
                        THEN r.payload_resumo->'attachedProfiles'->'attachedProfile'
                    WHEN JSONB_TYPEOF(r.payload_detalhe->'attachedProfiles') = 'array'
                        THEN r.payload_detalhe->'attachedProfiles'
                    WHEN JSONB_TYPEOF(r.payload_detalhe->'attachedProfiles'->'attachedProfile') = 'array'
                        THEN r.payload_detalhe->'attachedProfiles'->'attachedProfile'
                    ELSE '[]'::JSONB
                END
            ) AS p
            WHERE UPPER(COALESCE(p->>'reservationProfileType', '')) IN ('TRAVELAGENT', 'SOURCE', 'COMPANY', 'GROUP')
              AND NULLIF(TRIM(p->>'name'), '') IS NOT NULL
            ORDER BY CASE UPPER(COALESCE(p->>'reservationProfileType', ''))
                WHEN 'TRAVELAGENT' THEN 1
                WHEN 'SOURCE'      THEN 2
                WHEN 'COMPANY'     THEN 3
                WHEN 'GROUP'       THEN 4
                ELSE 9
            END
            LIMIT 1
        ) AS perfil_comercial,
        -- Fallback: reservationProfiles no payload de detalhe
        (
            SELECT NULLIF(TRIM(COALESCE(p->>'name', p->'profile'->'company'->>'companyName')), '')
            FROM JSONB_ARRAY_ELEMENTS(
                CASE
                    WHEN JSONB_TYPEOF(r.payload_detalhe->'reservationProfiles'->'reservationProfile') = 'array'
                        THEN r.payload_detalhe->'reservationProfiles'->'reservationProfile'
                    ELSE '[]'::JSONB
                END
            ) AS p
            WHERE UPPER(COALESCE(p->>'reservationProfileType', '')) IN ('TRAVELAGENT', 'SOURCE', 'COMPANY', 'GROUP')
              AND NULLIF(TRIM(COALESCE(p->>'name', p->'profile'->'company'->>'companyName')), '') IS NOT NULL
            ORDER BY CASE UPPER(COALESCE(p->>'reservationProfileType', ''))
                WHEN 'TRAVELAGENT' THEN 1
                WHEN 'SOURCE'      THEN 2
                WHEN 'COMPANY'     THEN 3
                WHEN 'GROUP'       THEN 4
                ELSE 9
            END
            LIMIT 1
        ) AS perfil_detalhe,
        -- Soma roomRates[].total (amount / amountAfterTax / amountBeforeTax)
        (
            SELECT NULLIF(SUM(
                COALESCE(
                    NULLIF((rr->'total'->>'amount')::NUMERIC, 0),
                    NULLIF((rr->'total'->>'amountAfterTax')::NUMERIC, 0),
                    NULLIF((rr->'total'->>'amountBeforeTax')::NUMERIC, 0),
                    0
                )
            ), 0)
            FROM JSONB_ARRAY_ELEMENTS(
                CASE
                    WHEN JSONB_TYPEOF(COALESCE(r.payload_detalhe, r.payload_resumo)->'roomStay'->'roomRates') = 'array'
                        THEN COALESCE(r.payload_detalhe, r.payload_resumo)->'roomStay'->'roomRates'
                    ELSE '[]'::JSONB
                END
            ) AS rr
        ) AS soma_room_rates
    FROM crm_staging.stg_ohip_reservas r
    WHERE COALESCE(r.is_pseudo_room, FALSE) = FALSE
      AND (r.payload_resumo IS NOT NULL OR r.payload_detalhe IS NOT NULL)
),
campos_corrigidos AS (
    SELECT
        b.resort,
        b.resv_name_id,
        LEFT(
            COALESCE(
                b.perfil_comercial,
                b.perfil_detalhe,
                NULLIF(TRIM(COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->>'sourceCodeDescription'), ''),
                NULLIF(TRIM(COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->>'sourceCode'), ''),
                NULLIF(TRIM(COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->>'bookingChannelCode'), ''),
                NULLIF(TRIM(COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->>'marketDescription'), ''),
                NULLIF(TRIM(COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->>'marketCode'), ''),
                'Direto'
            ),
            80
        ) AS novo_canal,
        ROUND(
            COALESCE(
                NULLIF((COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->'totalAmount'->>'amount')::NUMERIC, 0),
                NULLIF((COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->'totalAmount'->>'amountAfterTax')::NUMERIC, 0),
                NULLIF((COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->'totalAmount'->>'amountBeforeTax')::NUMERIC, 0),
                NULLIF((COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->'total'->>'amount')::NUMERIC, 0),
                NULLIF((COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->'total'->>'amountAfterTax')::NUMERIC, 0),
                NULLIF((COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->'total'->>'amountBeforeTax')::NUMERIC, 0),
                NULLIF((COALESCE(b.payload_detalhe, b.payload_resumo)->'revenuesAndBalances'->'totalRevenue'->>'amount')::NUMERIC, 0),
                NULLIF((b.payload_resumo->'roomStay'->'totalAmount'->>'amount')::NUMERIC, 0),
                NULLIF((b.payload_resumo->'revenuesAndBalances'->'totalRevenue'->>'amount')::NUMERIC, 0),
                b.soma_room_rates,
                CASE
                    WHEN b.noites > 0
                     AND COALESCE(
                         NULLIF((COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->'rateAmount'->>'amount')::NUMERIC, 0),
                         NULLIF((b.payload_resumo->'roomStay'->'rateAmount'->>'amount')::NUMERIC, 0)
                     ) IS NOT NULL
                    THEN COALESCE(
                        NULLIF((COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->'rateAmount'->>'amount')::NUMERIC, 0),
                        NULLIF((b.payload_resumo->'roomStay'->'rateAmount'->>'amount')::NUMERIC, 0)
                    ) * b.noites
                    ELSE NULL
                END
            ),
            2
        ) AS novo_valor,
        COALESCE(
            (COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->'guestCounts'->>'adults')::INTEGER,
            (COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->>'adultCount')::INTEGER,
            (b.payload_resumo->'roomStay'->>'adultCount')::INTEGER,
            (COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->'roomRates'->0->'guestCounts'->>'adults')::INTEGER
        ) AS novos_adultos,
        COALESCE(
            (COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->'guestCounts'->>'children')::INTEGER,
            (COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->>'childCount')::INTEGER,
            (b.payload_resumo->'roomStay'->>'childCount')::INTEGER,
            (COALESCE(b.payload_detalhe, b.payload_resumo)->'roomStay'->'roomRates'->0->'guestCounts'->>'children')::INTEGER
        ) AS novas_criancas
    FROM base_json b
)
UPDATE crm_staging.stg_ohip_reservas r
SET
    canal_compra = CASE
        WHEN UPPER(c.novo_canal) IN ('CHARME', 'CUMBUCO', 'MAGNA', 'TAIBA', 'ICARAIZI', UPPER(r.resort))
            THEN 'Direto'
        ELSE c.novo_canal
    END,
    valor_reserva = COALESCE(c.novo_valor, r.valor_reserva),
    qtd_adultos   = COALESCE(c.novos_adultos, r.qtd_adultos),
    qtd_criancas  = COALESCE(c.novas_criancas, r.qtd_criancas)
FROM campos_corrigidos c
WHERE r.resort = c.resort
  AND r.resv_name_id = c.resv_name_id;

-- ----------------------------------------------------------------------------
-- PASSO 1: Classificar lançamentos de consumo por reserva usando cfg_mapeamento_consumo
-- ----------------------------------------------------------------------------
CREATE TEMP TABLE tmp_consumo_reserva ON COMMIT DROP AS
WITH lancamentos_validos AS (
    SELECT
        t.resort,
        t.resv_name_id,
        t.origem_lancamento,
        UPPER(TRIM(COALESCE(t.trx_code, '')))     AS trx_code,
        UPPER(TRIM(COALESCE(t.package_code, ''))) AS package_code,
        UPPER(TRIM(COALESCE(t.revenue_group, ''))) AS revenue_group,
        TRIM(COALESCE(t.descricao, ''))           AS descricao,
        COALESCE(t.valor_lancamento, 0)           AS valor_lancamento
    FROM crm_staging.stg_ohip_transacoes t
),
regras_aplicadas AS (
    SELECT
        l.resort,
        l.resv_name_id,
        m.categoria_crm,
        m.marcar_exp_adicional,
        COALESCE(NULLIF(TRIM(m.nome_experiencia), ''), NULLIF(l.descricao, ''), l.package_code, l.trx_code) AS label_experiencia
    FROM lancamentos_validos l
    INNER JOIN crm_opera.cfg_mapeamento_consumo m
        ON m.ativo = TRUE
       AND (m.resort_code = '*' OR UPPER(m.resort_code) = UPPER(l.resort))
       AND (
            -- Para lançamentos de fólio, se ignorar_estorno_zero=TRUE exigimos valor > 0; pacotes podem ter valor embutido na tarifa (0 no item)
            m.ignorar_estorno_zero = FALSE
            OR l.origem_lancamento = 'PACKAGE'
            OR l.valor_lancamento > 0
       )
       AND (
            (m.tipo_regra = 'TRX_CODE'      AND l.trx_code <> ''      AND l.trx_code = UPPER(TRIM(m.valor_regra)))
         OR (m.tipo_regra = 'PACKAGE_CODE'  AND l.package_code <> ''  AND l.package_code = UPPER(TRIM(m.valor_regra)))
         OR (m.tipo_regra = 'REVENUE_GROUP' AND l.revenue_group <> '' AND l.revenue_group = UPPER(TRIM(m.valor_regra)))
         OR (m.tipo_regra = 'KEYWORD_DESC'  AND l.descricao <> ''     AND l.descricao ILIKE '%' || TRIM(m.valor_regra) || '%')
       )
)
SELECT
    resort,
    resv_name_id,
    CASE WHEN BOOL_OR(categoria_crm = 'SPA')              THEN 'Sim' ELSE 'Não' END AS utilizou_spa,
    CASE WHEN BOOL_OR(categoria_crm = 'RESTAURANTE')      THEN 'Sim' ELSE 'Não' END AS utilizou_restaurante,
    CASE WHEN BOOL_OR(categoria_crm = 'ESCOLA_KITE')      THEN 'Sim' ELSE 'Não' END AS utilizou_escola_kite,
    CASE WHEN BOOL_OR(categoria_crm = 'EXP_GASTRONOMICA') THEN 'Sim' ELSE 'Não' END AS utilizou_exp_gastronomicas,
    CASE WHEN BOOL_OR(categoria_crm = 'EXP_ADICIONAL' OR marcar_exp_adicional = TRUE)
         THEN 'Sim' ELSE 'Não'
    END AS teve_exp_adicionais,
    STRING_AGG(
        DISTINCT label_experiencia,
        ' | ' ORDER BY label_experiencia
    ) FILTER (WHERE categoria_crm = 'EXP_ADICIONAL' OR marcar_exp_adicional = TRUE) AS experiencias_adicionais_contratadas
FROM regras_aplicadas
GROUP BY resort, resv_name_id;

-- ----------------------------------------------------------------------------
-- PASSO 2: Atualizar fato_reserva_consumo (1 linha por resort + resv_name_id)
-- ----------------------------------------------------------------------------
INSERT INTO crm_opera.fato_reserva_consumo (
    resort,
    resv_name_id,
    numero_reserva,
    cpf_normalizado,
    status_reserva,
    data_compra,
    data_checkin,
    data_checkout,
    antecedencia_compra_dias,
    room_nights,
    valor_reserva,
    tarifa_utilizada,
    canal_compra,
    qtd_adultos,
    qtd_criancas,
    utilizou_spa,
    utilizou_restaurante,
    utilizou_escola_kite,
    utilizou_exp_gastronomicas,
    teve_exp_adicionais,
    experiencias_adicionais_contratadas,
    atualizado_em
)
SELECT
    r.resort,
    r.resv_name_id,
    COALESCE(NULLIF(TRIM(r.numero_reserva), ''), r.resv_name_id::TEXT) AS numero_reserva,
    CASE WHEN p.cpf_valido = TRUE THEN p.cpf_normalizado ELSE NULL END AS cpf_normalizado,
    LEFT(UPPER(TRIM(COALESCE(r.status_reserva, 'UNKNOWN'))), 30)       AS status_reserva,
    r.data_compra,
    r.data_checkin,
    r.data_checkout,
    CASE
        WHEN r.data_checkin IS NOT NULL AND r.data_compra IS NOT NULL
        THEN GREATEST(0, (r.data_checkin - r.data_compra))
        ELSE NULL
    END AS antecedencia_compra_dias,
    COALESCE(
        r.room_nights,
        CASE
            WHEN r.data_checkin IS NOT NULL AND r.data_checkout IS NOT NULL
            THEN GREATEST(0, (r.data_checkout - r.data_checkin))
            ELSE 0
        END
    ) AS room_nights,
    r.valor_reserva,
    LEFT(r.tarifa_utilizada, 50),
    LEFT(r.canal_compra, 80),
    COALESCE(r.qtd_adultos, 0),
    COALESCE(r.qtd_criancas, 0),
    COALESCE(c.utilizou_spa, 'Não'),
    COALESCE(c.utilizou_restaurante, 'Não'),
    COALESCE(c.utilizou_escola_kite, 'Não'),
    COALESCE(c.utilizou_exp_gastronomicas, 'Não'),
    COALESCE(c.teve_exp_adicionais, 'Não'),
    c.experiencias_adicionais_contratadas,
    NOW()
FROM crm_staging.stg_ohip_reservas r
LEFT JOIN crm_staging.stg_ohip_perfis p
    ON p.profile_id = r.primary_profile_id
LEFT JOIN tmp_consumo_reserva c
    ON c.resort = r.resort
   AND c.resv_name_id = r.resv_name_id
WHERE COALESCE(r.is_pseudo_room, FALSE) = FALSE
ON CONFLICT (resort, resv_name_id) DO UPDATE SET
    numero_reserva                      = EXCLUDED.numero_reserva,
    cpf_normalizado                     = EXCLUDED.cpf_normalizado,
    status_reserva                      = EXCLUDED.status_reserva,
    data_compra                         = EXCLUDED.data_compra,
    data_checkin                        = EXCLUDED.data_checkin,
    data_checkout                       = EXCLUDED.data_checkout,
    antecedencia_compra_dias            = EXCLUDED.antecedencia_compra_dias,
    room_nights                         = EXCLUDED.room_nights,
    valor_reserva                       = EXCLUDED.valor_reserva,
    tarifa_utilizada                    = EXCLUDED.tarifa_utilizada,
    canal_compra                        = EXCLUDED.canal_compra,
    qtd_adultos                         = EXCLUDED.qtd_adultos,
    qtd_criancas                        = EXCLUDED.qtd_criancas,
    utilizou_spa                        = EXCLUDED.utilizou_spa,
    utilizou_restaurante                = EXCLUDED.utilizou_restaurante,
    utilizou_escola_kite                = EXCLUDED.utilizou_escola_kite,
    utilizou_exp_gastronomicas          = EXCLUDED.utilizou_exp_gastronomicas,
    teve_exp_adicionais                 = EXCLUDED.teve_exp_adicionais,
    experiencias_adicionais_contratadas = EXCLUDED.experiencias_adicionais_contratadas,
    atualizado_em                       = NOW();

-- ----------------------------------------------------------------------------
-- PASSO 3: Consolidar dim_hospede_cpf (Golden Record por CPF + Métricas Rede)
-- Escolhe os atributos cadastrais mais recentes não-nulos entre perfis do mesmo CPF
-- ----------------------------------------------------------------------------
WITH perfis_ordenados AS (
    SELECT
        p.cpf_normalizado,
        p.cpf_formatado,
        NULLIF(TRIM(p.nome_completo), '')   AS nome_completo,
        NULLIF(LOWER(TRIM(p.email)), '')    AS email,
        NULLIF(TRIM(p.sexo), '')            AS sexo,
        p.data_nascimento,
        NULLIF(TRIM(p.estado_civil), '')    AS estado_civil,
        NULLIF(TRIM(p.nacionalidade), '')   AS nacionalidade,
        NULLIF(TRIM(p.cidade), '')          AS cidade,
        NULLIF(TRIM(p.estado), '')          AS estado,
        NULLIF(TRIM(p.pais), '')            AS pais,
        COALESCE(p.last_modify_ts, p.ingested_at) AS ref_ts
    FROM crm_staging.stg_ohip_perfis p
    WHERE p.cpf_valido = TRUE
      AND p.cpf_normalizado IS NOT NULL
),
golden_profile AS (
    SELECT DISTINCT ON (cpf_normalizado)
        cpf_normalizado,
        cpf_formatado,
        FIRST_VALUE(nome_completo) OVER w_nome          AS nome_completo,
        FIRST_VALUE(email)         OVER w_email         AS email,
        FIRST_VALUE(sexo)          OVER w_sexo          AS sexo,
        FIRST_VALUE(data_nascimento) OVER w_nasc        AS data_nascimento,
        FIRST_VALUE(estado_civil)  OVER w_civil         AS estado_civil,
        FIRST_VALUE(nacionalidade) OVER w_nac           AS nacionalidade,
        FIRST_VALUE(cidade)        OVER w_cidade        AS cidade,
        FIRST_VALUE(estado)        OVER w_estado        AS estado,
        FIRST_VALUE(pais)          OVER w_pais          AS pais
    FROM perfis_ordenados
    WINDOW
        w_nome   AS (PARTITION BY cpf_normalizado ORDER BY (nome_completo IS NULL),   ref_ts DESC),
        w_email  AS (PARTITION BY cpf_normalizado ORDER BY (email IS NULL),           ref_ts DESC),
        w_sexo   AS (PARTITION BY cpf_normalizado ORDER BY (sexo IS NULL),            ref_ts DESC),
        w_nasc   AS (PARTITION BY cpf_normalizado ORDER BY (data_nascimento IS NULL), ref_ts DESC),
        w_civil  AS (PARTITION BY cpf_normalizado ORDER BY (estado_civil IS NULL),    ref_ts DESC),
        w_nac    AS (PARTITION BY cpf_normalizado ORDER BY (nacionalidade IS NULL),   ref_ts DESC),
        w_cidade AS (PARTITION BY cpf_normalizado ORDER BY (cidade IS NULL),          ref_ts DESC),
        w_estado AS (PARTITION BY cpf_normalizado ORDER BY (estado IS NULL),          ref_ts DESC),
        w_pais   AS (PARTITION BY cpf_normalizado ORDER BY (pais IS NULL),            ref_ts DESC)
    ORDER BY cpf_normalizado, ref_ts DESC
),
metricas_cpf AS (
    SELECT
        f.cpf_normalizado,
        COUNT(*) FILTER (
            WHERE COALESCE(sr.contabilizar_reserva, TRUE) = TRUE
        )::INTEGER AS qtd_reservas_cpf,
        COUNT(*) FILTER (
            WHERE COALESCE(sr.contabilizar_checkout, f.status_reserva = 'CHECKED OUT') = TRUE
        )::INTEGER AS qtd_checkouts_cpf,
        COUNT(*) FILTER (
            WHERE COALESCE(sr.contabilizar_abandonada, f.status_reserva IN ('CANCELLED', 'CANCELED', 'NO SHOW')) = TRUE
        )::INTEGER AS qtd_reservas_abandonadas_cpf,
        STRING_AGG(
            DISTINCT COALESCE(cr.nome_exibicao, f.resort),
            ', ' ORDER BY COALESCE(cr.nome_exibicao, f.resort)
        ) FILTER (
            WHERE COALESCE(sr.contabilizar_checkout, f.status_reserva = 'CHECKED OUT') = TRUE
               OR f.status_reserva IN ('CHECKED IN', 'IN HOUSE')
        ) AS resorts_hospedados
    FROM crm_opera.fato_reserva_consumo f
    LEFT JOIN crm_opera.cfg_status_reserva sr
        ON UPPER(sr.status_opera) = UPPER(f.status_reserva)
    LEFT JOIN crm_opera.cfg_resorts cr
        ON UPPER(cr.resort_code) = UPPER(f.resort)
    WHERE f.cpf_normalizado IS NOT NULL
    GROUP BY f.cpf_normalizado
),
consolidado AS (
    SELECT
        g.cpf_normalizado,
        g.cpf_formatado,
        g.nome_completo,
        g.email,
        g.sexo,
        CASE
            WHEN g.data_nascimento IS NOT NULL
             AND g.data_nascimento <= CURRENT_DATE
             AND EXTRACT(YEAR FROM AGE(CURRENT_DATE, g.data_nascimento)) BETWEEN 0 AND 120
            THEN EXTRACT(YEAR FROM AGE(CURRENT_DATE, g.data_nascimento))::INTEGER
            ELSE NULL
        END AS idade,
        g.estado_civil,
        g.nacionalidade,
        g.cidade,
        g.estado,
        g.pais,
        COALESCE(m.qtd_reservas_cpf, 0)             AS qtd_reservas_cpf,
        COALESCE(m.qtd_checkouts_cpf, 0)            AS qtd_checkouts_cpf,
        CASE WHEN COALESCE(m.qtd_checkouts_cpf, 0) > 2 THEN 'Sim' ELSE 'Não' END AS hospede_recorrente_gt2,
        COALESCE(m.qtd_reservas_abandonadas_cpf, 0) AS qtd_reservas_abandonadas_cpf,
        m.resorts_hospedados
    FROM golden_profile g
    LEFT JOIN metricas_cpf m
        ON m.cpf_normalizado = g.cpf_normalizado
)
INSERT INTO crm_opera.dim_hospede_cpf (
    cpf_normalizado,
    cpf_formatado,
    nome_completo,
    email,
    sexo,
    idade,
    faixa_etaria,
    estado_civil,
    nacionalidade,
    cidade,
    estado,
    pais,
    qtd_reservas_cpf,
    qtd_checkouts_cpf,
    hospede_recorrente_gt2,
    qtd_reservas_abandonadas_cpf,
    resorts_hospedados,
    atualizado_em
)
SELECT
    c.cpf_normalizado,
    c.cpf_formatado,
    c.nome_completo,
    c.email,
    c.sexo,
    c.idade,
    CASE
        WHEN c.idade IS NULL      THEN 'Não informado'
        WHEN c.idade < 18         THEN 'Menor de 18'
        WHEN c.idade BETWEEN 18 AND 24 THEN '18-24'
        WHEN c.idade BETWEEN 25 AND 34 THEN '25-34'
        WHEN c.idade BETWEEN 35 AND 44 THEN '35-44'
        WHEN c.idade BETWEEN 45 AND 54 THEN '45-54'
        WHEN c.idade BETWEEN 55 AND 64 THEN '55-64'
        ELSE '65+'
    END AS faixa_etaria,
    c.estado_civil,
    c.nacionalidade,
    c.cidade,
    c.estado,
    c.pais,
    c.qtd_reservas_cpf,
    c.qtd_checkouts_cpf,
    c.hospede_recorrente_gt2,
    c.qtd_reservas_abandonadas_cpf,
    c.resorts_hospedados,
    NOW()
FROM consolidado c
ON CONFLICT (cpf_normalizado) DO UPDATE SET
    cpf_formatado                = EXCLUDED.cpf_formatado,
    nome_completo                = EXCLUDED.nome_completo,
    email                        = EXCLUDED.email,
    sexo                         = EXCLUDED.sexo,
    idade                        = EXCLUDED.idade,
    faixa_etaria                 = EXCLUDED.faixa_etaria,
    estado_civil                 = EXCLUDED.estado_civil,
    nacionalidade                = EXCLUDED.nacionalidade,
    cidade                       = EXCLUDED.cidade,
    estado                       = EXCLUDED.estado,
    pais                         = EXCLUDED.pais,
    qtd_reservas_cpf             = EXCLUDED.qtd_reservas_cpf,
    qtd_checkouts_cpf            = EXCLUDED.qtd_checkouts_cpf,
    hospede_recorrente_gt2       = EXCLUDED.hospede_recorrente_gt2,
    qtd_reservas_abandonadas_cpf = EXCLUDED.qtd_reservas_abandonadas_cpf,
    resorts_hospedados           = EXCLUDED.resorts_hospedados,
    atualizado_em                = NOW();

-- ----------------------------------------------------------------------------
-- PASSO 4: Backfill de check_text a partir de payload_json->>'checkDetailsInfo'
--          e extração estruturada dos itens (pratos/bebidas) do Simphony
-- ----------------------------------------------------------------------------
UPDATE crm_staging.stg_ohip_check_details
SET check_text = NULLIF(BTRIM(payload_json->>'checkDetailsInfo', E' \t\r\n'), '')
WHERE check_text IS NULL
  AND NULLIF(BTRIM(payload_json->>'checkDetailsInfo', E' \t\r\n'), '') IS NOT NULL;

UPDATE crm_staging.stg_ohip_check_details
SET check_date = CASE
    WHEN (REGEXP_MATCH(check_text, '([0-9]{2})/([0-9]{2})/([0-9]{4})'))[1]::INTEGER BETWEEN 1 AND 12
     AND (REGEXP_MATCH(check_text, '([0-9]{2})/([0-9]{2})/([0-9]{4})'))[2]::INTEGER BETWEEN 1 AND 31
    THEN MAKE_DATE(
        (REGEXP_MATCH(check_text, '([0-9]{2})/([0-9]{2})/([0-9]{4})'))[3]::INTEGER,
        (REGEXP_MATCH(check_text, '([0-9]{2})/([0-9]{2})/([0-9]{4})'))[1]::INTEGER,
        (REGEXP_MATCH(check_text, '([0-9]{2})/([0-9]{2})/([0-9]{4})'))[2]::INTEGER
    )
    WHEN (REGEXP_MATCH(check_text, '([0-9]{2})/([0-9]{2})/([0-9]{4})'))[2]::INTEGER BETWEEN 1 AND 12
     AND (REGEXP_MATCH(check_text, '([0-9]{2})/([0-9]{2})/([0-9]{4})'))[1]::INTEGER BETWEEN 1 AND 31
    THEN MAKE_DATE(
        (REGEXP_MATCH(check_text, '([0-9]{2})/([0-9]{2})/([0-9]{4})'))[3]::INTEGER,
        (REGEXP_MATCH(check_text, '([0-9]{2})/([0-9]{2})/([0-9]{4})'))[2]::INTEGER,
        (REGEXP_MATCH(check_text, '([0-9]{2})/([0-9]{2})/([0-9]{4})'))[1]::INTEGER
    )
    ELSE NULL
END
WHERE check_date IS NULL
  AND check_text ~ '[0-9]{2}/[0-9]{2}/[0-9]{4}';

WITH linhas_check AS (
    SELECT
        c.resort,
        c.check_no,
        c.resv_name_id,
        f.cpf_normalizado,
        COALESCE(c.check_date, f.data_checkin) AS data_consumo,
        u.linha_no,
        BTRIM(u.linha_txt, E' \t\r') AS linha_txt
    FROM crm_staging.stg_ohip_check_details c
    LEFT JOIN crm_opera.fato_reserva_consumo f
        ON f.resort = c.resort
       AND f.resv_name_id = c.resv_name_id
    CROSS JOIN LATERAL UNNEST(STRING_TO_ARRAY(COALESCE(c.check_text, ''), E'\n'))
        WITH ORDINALITY AS u(linha_txt, linha_no)
    WHERE c.check_text IS NOT NULL
),
matches_check AS (
    SELECT
        resort,
        check_no,
        linha_no::INTEGER AS linha_no,
        resv_name_id,
        cpf_normalizado,
        data_consumo,
        REGEXP_MATCH(
            linha_txt,
            '^([0-9]+)[[:space:]]+(.+)[[:space:]]+R?\$?(-?[0-9]+[.,][0-9]{2})$'
        ) AS m
    FROM linhas_check
    WHERE linha_txt <> ''
),
itens_extraidos AS (
    SELECT
        resort,
        check_no,
        linha_no,
        resv_name_id,
        cpf_normalizado,
        data_consumo,
        m[1]::INTEGER AS quantidade,
        REGEXP_REPLACE(
            REGEXP_REPLACE(
                BTRIM(m[2], E' \t'),
                '[[:space:]]*@([[:space:]]*[0-9]+[.,][0-9]{2})?[[:space:]]*$',
                ''
            ),
            '[[:space:]]+',
            ' ',
            'g'
        ) AS item_nome,
        REPLACE(m[3], ',', '.')::NUMERIC(14, 2) AS valor_item
    FROM matches_check
    WHERE m IS NOT NULL
)
INSERT INTO crm_opera.fato_consumo_simphony_itens (
    resort,
    check_no,
    linha_no,
    resv_name_id,
    cpf_normalizado,
    data_consumo,
    quantidade,
    item_nome,
    valor_item,
    atualizado_em
)
SELECT
    resort,
    check_no,
    linha_no,
    resv_name_id,
    cpf_normalizado,
    data_consumo,
    quantidade,
    item_nome,
    valor_item,
    NOW()
FROM itens_extraidos
WHERE UPPER(item_nome) NOT IN (
    'SUBTOTAL', 'TOTAL', 'PAYMENT', 'PAGAMENTO', 'TAX', 'TAXA',
    'SERVICO', 'SERVICE', 'SERVICE CHARGE', 'TAXA DE SERVICO',
    'ROOM CHARGE', 'CHANGE', 'TROCO', 'DISCOUNT', 'DESCONTO'
)
ON CONFLICT (resort, check_no, linha_no) DO UPDATE SET
    resv_name_id    = COALESCE(EXCLUDED.resv_name_id, crm_opera.fato_consumo_simphony_itens.resv_name_id),
    cpf_normalizado = COALESCE(EXCLUDED.cpf_normalizado, crm_opera.fato_consumo_simphony_itens.cpf_normalizado),
    data_consumo    = COALESCE(EXCLUDED.data_consumo, crm_opera.fato_consumo_simphony_itens.data_consumo),
    quantidade      = EXCLUDED.quantidade,
    item_nome       = EXCLUDED.item_nome,
    valor_item      = EXCLUDED.valor_item,
    atualizado_em   = NOW();

COMMIT;
