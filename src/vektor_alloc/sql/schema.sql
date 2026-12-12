-- Vektor-Alloc canonical schema v0.1 (DuckDB)
--
-- Two principles:
--   1. No patient-level table exists anywhere. The smallest unit is an aggregate cell that the
--      edge collector has already k-anonymised (k >= 5, with secondary suppression).
--   2. Core tables are country-neutral; everything tied to KHVVG/KHAG lives in the ref_* cartridge.
--
-- Changes against the first draft, with the reason:
--   * The service cube is annual (site x year x Leistungsgruppe), not monthly x DRG. At monthly DRG
--     grain most cells fall below k=5 and the suppressed case mass is too large to use. DRG detail
--     is kept annually with small cells rolled into '*OTHER*'; time series live in fact_site_quarter.
--   * case_count is nullable: a suppressed cell keeps its row (the site provides the LG) but no numbers.
--   * Vorhalte and rDRG weights are both stored, as effective weights (short/long stay and transfer
--     adjustments applied per case at the edge, as in InEK's concept of 28.09.2026).
--   * ICU is days (Verweildauer-Intensiv), not ventilation hours (Beatmungsstunden); both are kept.
--   * Procurement lines carry units_per_uom so that box and piece prices can be compared.
--   * No foreign-key constraints: DuckDB cannot update rows that are referenced, which blocks reloads.
--     Referential integrity is checked by query instead.

-- ============================================================
-- 1. CORE
-- ============================================================
CREATE TABLE IF NOT EXISTS dim_site (
    site_id         VARCHAR PRIMARY KEY,   -- DE: Standortnummer (9 digits)
    site_name       VARCHAR,
    group_id        VARCHAR NOT NULL,      -- client group (tenant) or operator of an external site
    is_client       BOOLEAN NOT NULL,      -- TRUE: site of the client group, data from the edge collector
    region_code     VARCHAR NOT NULL,      -- ISO 3166-2, e.g. DE-NI
    beds_general        INTEGER,
    beds_icu            INTEGER,
    emergency_tier      VARCHAR,           -- G-BA Notfallstufe
    icu_tier            VARCHAR,           -- None | Basis | Komplex | Hochkomplex (Anlage 1 LG064)
    or_minutes_capacity BIGINT,            -- annual site OR-minute ceiling
    site_overhead_eur   DOUBLE,            -- annual site-level fixed overhead (KAG 7+8 / central admin)
    data_source         VARCHAR NOT NULL,  -- EDGE_S21 | INEK_PUBLICATION | GBA_QB | SYNTHETIC
    valid_from          DATE NOT NULL
);

CREATE TABLE IF NOT EXISTS fact_site_service_year (
    site_id                VARCHAR NOT NULL,
    data_year              INTEGER NOT NULL,   -- year of discharge
    service_group_code     VARCHAR NOT NULL,   -- DE: LG001..LG065, LG999, *MISSING*, *INVALID*
    care_setting           VARCHAR NOT NULL,   -- INPATIENT | HYBRID_DRG | EXCLUDED
    case_count             BIGINT,             -- NULL when suppressed
    valued_case_count      BIGINT,             -- cases with a valued DRG in the catalog
    sum_vorhalte_br        DOUBLE,             -- sum of effective Vorhalte-Bewertungsrelationen
    sum_rdrg_br            DOUBLE,             -- sum of effective rDRG-Bewertungsrelationen
    sum_los_days           BIGINT,
    sum_icu_days           DOUBLE,
    sum_ventilation_hours  BIGINT,
    is_suppressed          BOOLEAN NOT NULL,
    source                 VARCHAR NOT NULL,
    PRIMARY KEY (site_id, data_year, service_group_code, care_setting)
);

CREATE TABLE IF NOT EXISTS fact_site_service_drg_year (
    site_id             VARCHAR NOT NULL,
    data_year           INTEGER NOT NULL,
    service_group_code  VARCHAR NOT NULL,
    care_setting        VARCHAR NOT NULL,
    drg_code            VARCHAR NOT NULL,      -- aG-DRG code or *OTHER* (cells below k rolled up)
    case_count          BIGINT NOT NULL,
    valued_case_count   BIGINT,
    sum_vorhalte_br     DOUBLE,
    sum_rdrg_br         DOUBLE,
    sum_los_days        BIGINT,
    source              VARCHAR NOT NULL,
    PRIMARY KEY (site_id, data_year, service_group_code, care_setting, drg_code)
);

CREATE TABLE IF NOT EXISTS fact_site_quarter (
    site_id          VARCHAR NOT NULL,
    data_year        INTEGER NOT NULL,
    period_quarter   DATE NOT NULL,            -- first day of the quarter
    care_setting     VARCHAR NOT NULL,
    case_count       BIGINT,
    sum_vorhalte_br  DOUBLE,
    sum_rdrg_br      DOUBLE,
    is_suppressed    BOOLEAN NOT NULL,
    source           VARCHAR NOT NULL,
    PRIMARY KEY (site_id, period_quarter, care_setting)
);


CREATE TABLE IF NOT EXISTS fact_site_stay_bucket (
    site_id                VARCHAR NOT NULL,
    data_year              INTEGER NOT NULL,
    service_group_code     VARCHAR NOT NULL,
    care_setting           VARCHAR NOT NULL,
    stay_bucket            VARCHAR NOT NULL,   -- '0_nights' | '1_2_nights' | '3plus_nights'
    case_count             BIGINT,             -- NULL when suppressed (k >= 5 + secondary suppression)
    sum_vorhalte_br        DOUBLE,
    sum_rdrg_br            DOUBLE,
    is_suppressed          BOOLEAN NOT NULL,
    source                 VARCHAR NOT NULL,
    PRIMARY KEY (site_id, data_year, service_group_code, care_setting, stay_bucket)
);

CREATE TABLE IF NOT EXISTS fact_site_resources (
    site_id                   VARCHAR NOT NULL,
    data_year                 INTEGER NOT NULL,
    service_group_code        VARCHAR NOT NULL,   -- or 'SITE_OVERHEAD'
    physician_fte_specialist  DOUBLE,             -- Facharzt-VK (Arztqualifikation_Leistungsgruppen)
    physician_fte_resident    DOUBLE,
    nursing_fte_bedside       DOUBLE,
    or_minutes_used           BIGINT,
    cost_personnel_eur        DOUBLE,             -- InEK Kostenartengruppen 1-3
    cost_pharma_eur           DOUBLE,             -- 4a + 4b
    cost_implants_eur         DOUBLE,             -- 5
    cost_med_supplies_eur     DOUBLE,             -- 6a + 6b
    cost_ext_services_eur     DOUBLE,             -- 6c
    cost_infra_eur            DOUBLE,             -- 7 + 8
    PRIMARY KEY (site_id, data_year, service_group_code)
);

-- ============================================================
-- 2. ENGINE P: B2B PROCUREMENT LEDGER (no patient data)
-- ============================================================
CREATE TABLE IF NOT EXISTS fact_procurement_lines (
    tx_id                VARCHAR PRIMARY KEY,
    site_id              VARCHAR NOT NULL,
    invoice_date         DATE NOT NULL,
    vendor_id_hash       VARCHAR NOT NULL,
    raw_sku_desc         VARCHAR NOT NULL,
    std_product_code     VARCHAR,              -- GTIN / PZN / UDI-DI / eCl@ss after normalisation
    inek_cost_group      VARCHAR NOT NULL,     -- '4a','4b','5','6a','6b','6c'
    unit_of_measure      VARCHAR NOT NULL,     -- as invoiced: ST, PCK, KAR ...
    units_per_uom        DOUBLE NOT NULL DEFAULT 1,  -- base units per invoiced unit (box of 10 -> 10)
    quantity             DOUBLE NOT NULL,
    net_unit_price_eur   DOUBLE NOT NULL,      -- per invoiced unit
    contract_rebate_pct  DOUBLE
);

-- ============================================================
-- 3. CARTRIDGE: GERMANY (KHVVG / KHAG)
-- ============================================================
CREATE TABLE IF NOT EXISTS ref_service_group (
    service_group_code    VARCHAR PRIMARY KEY,  -- LG001..LG065 per § 21 spec of 27.11.2026
    lg_name               VARCHAR NOT NULL,
    is_active             BOOLEAN NOT NULL,     -- 61 active; LG003/016/047/065 'nicht belegt'
    min_specialist_fte    DOUBLE,               -- Anlage 1 zu § 135e SGB V (not loaded yet)
    required_related_lgs  VARCHAR[],
    min_case_threshold    INTEGER               -- Mindestvorhaltezahl; none issued for 2027
);

CREATE TABLE IF NOT EXISTS ref_drg_weight (
    catalog_version            VARCHAR NOT NULL,   -- e.g. 'aG-DRG 2027 HA'
    drg_code                   VARCHAR NOT NULL,
    mdc                        VARCHAR,
    partition                  VARCHAR,
    label                      VARCHAR,
    br_ha                      DOUBLE,
    vorhalte_br                DOUBLE,
    rdrg_br                    DOUBLE,
    mvwd                       DOUBLE,
    ugvd_first_day             INTEGER,
    ugvd_br_day                DOUBLE,
    ugvd_vorhalte_br_day       DOUBLE,
    ugvd_rdrg_br_day           DOUBLE,
    ogvd_first_day             INTEGER,
    ogvd_br_day                DOUBLE,
    ogvd_vorhalte_br_day       DOUBLE,
    ogvd_rdrg_br_day           DOUBLE,
    transfer_br_day            DOUBLE,
    transfer_vorhalte_br_day   DOUBLE,
    transfer_rdrg_br_day       DOUBLE,
    is_transfer_drg            BOOLEAN,
    PRIMARY KEY (catalog_version, drg_code)
);

-- Leistungsgruppen assigned by the Land (§ 6a Abs. 6 KHG), with any Planfallzahl.
CREATE TABLE IF NOT EXISTS ref_lg_assignment (
    land                VARCHAR NOT NULL,
    target_year         INTEGER NOT NULL,
    site_id             VARCHAR NOT NULL,
    service_group_code  VARCHAR NOT NULL,
    assigned            BOOLEAN NOT NULL,
    plan_cases          DOUBLE,              -- Planfallzahl; NULL if the Land set none
    source              VARCHAR NOT NULL,
    PRIMARY KEY (target_year, site_id, service_group_code)
);

-- Case number and Vorhalte case mix of sites outside the client group (§ 37 Abs. 2 KHG basis).
-- Client sites are read from fact_site_service_year instead.
CREATE TABLE IF NOT EXISTS ref_site_lg_basis (
    land                VARCHAR NOT NULL,
    data_year           INTEGER NOT NULL,
    site_id             VARCHAR NOT NULL,
    service_group_code  VARCHAR NOT NULL,
    case_count          DOUBLE,
    sum_vorhalte_br     DOUBLE,
    source              VARCHAR NOT NULL,
    PRIMARY KEY (data_year, site_id, service_group_code)
);

-- Vorhaltevolumen per Land and LG (InEK steps 1+2; 2024 case data for target years 2026-2029).
CREATE TABLE IF NOT EXISTS ref_land_lg_volume (
    land                 VARCHAR NOT NULL,
    target_year          INTEGER NOT NULL,
    service_group_code   VARCHAR NOT NULL,
    vorhaltevolumen_br   DOUBLE NOT NULL,
    basis_data_year      INTEGER NOT NULL,
    source               VARCHAR NOT NULL,
    PRIMARY KEY (land, target_year, service_group_code)
);

CREATE TABLE IF NOT EXISTS ref_land_base_rate (
    land      VARCHAR NOT NULL,
    year      INTEGER NOT NULL,
    lbfw_eur  DOUBLE NOT NULL,
    source    VARCHAR NOT NULL,
    PRIMARY KEY (land, year)
);

-- InEK aG-DRG-Report-Browser norm costs per DRG (ex-Pflegebudget: KAG 2 bedside nursing excluded).
CREATE TABLE IF NOT EXISTS ref_drg_cost_norm (
    matrix_version      VARCHAR NOT NULL,  -- e.g. 'aG-DRG-Report-Browser 2026 (Kosten 2024)'
    drg_code            VARCHAR NOT NULL,
    kag_1               DOUBLE,            -- Ärztlicher Dienst
    kag_3               DOUBLE,            -- Med.-techn. Dienst / Funktionsdienst
    kag_4a              DOUBLE,            -- Arzneimittel
    kag_4b              DOUBLE,            -- Arzneimittel Einzelkosten
    kag_5               DOUBLE,            -- Implantate / Transplantate
    kag_6a              DOUBLE,            -- Übriger med. Bedarf
    kag_6b              DOUBLE,            -- Übriger med. Bedarf Einzelkosten
    kag_6c              DOUBLE,            -- Med. Fremdleistungen
    kag_7               DOUBLE,            -- Med. Infrastruktur
    kag_8               DOUBLE,            -- Nicht-med. Infrastruktur
    kst_op_eur          DOUBLE,            -- Kostenstelle 4 (OP-Bereich), proxy for OR load
    var_material_eur    DOUBLE,            -- sum(kag_4a..kag_6c)
    infra_eur           DOUBLE,            -- kag_7 + kag_8
    norm_ex_pflege_eur  DOUBLE,            -- kag_1 + kag_3 + var_material_eur + infra_eur
    PRIMARY KEY (matrix_version, drg_code)
);
