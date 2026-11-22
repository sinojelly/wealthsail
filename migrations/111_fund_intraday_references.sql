CREATE TABLE reference.fund_intraday_reference_links (
    fund_market TEXT NOT NULL DEFAULT 'FUND_CN' CHECK (fund_market='FUND_CN'),
    fund_code TEXT NOT NULL CHECK (fund_code ~ '^[0-9]{6}$'),
    relation_kind TEXT NOT NULL CHECK (relation_kind IN ('TARGET_ETF','TRACKED_INDEX','SELF_LISTED_PRICE')),
    target_market TEXT NOT NULL CHECK (target_market IN ('SSE','SZSE','CNINDEX')),
    target_symbol TEXT NOT NULL CHECK (target_symbol ~ '^[0-9]{6}$'),
    target_name TEXT NOT NULL CHECK (length(btrim(target_name)) BETWEEN 1 AND 200),
    provider_symbol TEXT NOT NULL CHECK (length(btrim(provider_symbol)) BETWEEN 1 AND 40),
    source_uri TEXT NOT NULL CHECK (source_uri ~ '^https://[^[:space:]]+$'),
    mapping_version TEXT NOT NULL CHECK (length(btrim(mapping_version)) BETWEEN 1 AND 100),
    effective_from DATE NOT NULL,
    effective_to DATE,
    verified_at TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'VERIFIED' CHECK (status IN ('VERIFIED','DISABLED')),
    PRIMARY KEY (fund_market,fund_code,relation_kind,target_market,target_symbol,effective_from),
    CHECK (effective_to IS NULL OR effective_to>=effective_from)
);

INSERT INTO reference.fund_intraday_reference_links
    (fund_code,relation_kind,target_market,target_symbol,target_name,provider_symbol,
     source_uri,mapping_version,effective_from,verified_at)
VALUES
    ('024194','TARGET_ETF','SZSE','159206','卫星ETF永赢','sz159206',
     'https://pdf.dfcfw.com/pdf/H2_AN202610271830983030_1.pdf',
     'maxwealth-2026-q3-target-etf-v1','2026-11-22','2026-11-22T00:00:00+08:00'),
    ('024195','TARGET_ETF','SZSE','159206','卫星ETF永赢','sz159206',
     'https://pdf.dfcfw.com/pdf/H2_AN202610271830983030_1.pdf',
     'maxwealth-2026-q3-target-etf-v1','2026-11-22','2026-11-22T00:00:00+08:00');

CREATE TABLE reference.market_calendar_confirmations (
    market TEXT NOT NULL,
    calendar_date DATE NOT NULL,
    is_trading_day BOOLEAN NOT NULL,
    source_uri TEXT NOT NULL CHECK (source_uri ~ '^https://[^[:space:]]+$'),
    source_version TEXT NOT NULL CHECK (length(btrim(source_version)) BETWEEN 1 AND 100),
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY (market,calendar_date)
);

-- The published SSE 2026 calendar, including weekends, confirms this year
-- only. Never extrapolate unpublished years from working-week conventions.
INSERT INTO reference.market_calendar_confirmations
    (market,calendar_date,is_trading_day,source_uri,source_version,confirmed_at)
SELECT 'SSE',d::date,
       extract(isodow FROM d)<6
       AND NOT (d::date BETWEEN DATE '2026-01-01' AND DATE '2026-01-03'
             OR d::date BETWEEN DATE '2026-02-15' AND DATE '2026-02-23'
             OR d::date BETWEEN DATE '2026-04-04' AND DATE '2026-04-06'
             OR d::date BETWEEN DATE '2026-05-01' AND DATE '2026-05-05'
             OR d::date BETWEEN DATE '2026-06-19' AND DATE '2026-06-21'
             OR d::date BETWEEN DATE '2026-09-25' AND DATE '2026-09-27'
             OR d::date BETWEEN DATE '2026-10-01' AND DATE '2026-10-07'),
       'https://www.sse.com.cn/disclosure/dealinstruc/closed/',
       'sse-2026-annual-closed-sessions-v1','2026-11-22T00:00:00+08:00'
FROM generate_series(DATE '2026-01-01',DATE '2026-12-31',INTERVAL '1 day') d;

INSERT INTO reference.trading_calendars(market,calendar_date,is_trading_day,timezone)
SELECT market,calendar_date,is_trading_day,'Asia/Shanghai'
FROM reference.market_calendar_confirmations
ON CONFLICT (market,calendar_date) DO UPDATE SET is_trading_day=EXCLUDED.is_trading_day;

CREATE TABLE market.intraday_reference_quotes (
    target_market TEXT NOT NULL,
    target_symbol TEXT NOT NULL CHECK (target_symbol ~ '^[0-9]{6}$'),
    metric_kind TEXT NOT NULL CHECK (metric_kind IN ('ETF_MARKET_PRICE_RETURN','INDEX_PRICE_RETURN')),
    provider TEXT NOT NULL CHECK (length(btrim(provider)) BETWEEN 1 AND 100),
    quote_as_of TIMESTAMPTZ,
    fetched_at TIMESTAMPTZ NOT NULL,
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload)='object'),
    PRIMARY KEY (target_market,target_symbol,metric_kind,provider)
);

-- Leases deliberately omit provider so primary/backup providers and linked
-- A/C share classes all contend for the same public reference identity.
CREATE TABLE market.intraday_reference_refresh_state (
    target_market TEXT NOT NULL,
    target_symbol TEXT NOT NULL CHECK (target_symbol ~ '^[0-9]{6}$'),
    metric_kind TEXT NOT NULL CHECK (metric_kind IN ('ETF_MARKET_PRICE_RETURN','INDEX_PRICE_RETURN')),
    lease_token UUID,
    lease_until TIMESTAMPTZ,
    next_refresh_at TIMESTAMPTZ NOT NULL,
    last_attempt_at TIMESTAMPTZ NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0 CHECK (failures>=0),
    error_code TEXT,
    PRIMARY KEY (target_market,target_symbol,metric_kind)
);

CREATE TABLE market.intraday_reference_request_budgets (
    user_id UUID PRIMARY KEY,
    accepted_at TIMESTAMPTZ[] NOT NULL DEFAULT '{}',
    CHECK (cardinality(accepted_at)<=12)
);

-- A process-local semaphore cannot enforce the upstream limit across API
-- workers. These two pre-created rows are short token leases; no database
-- transaction or row lock is retained during the network operation.
CREATE TABLE market.intraday_reference_provider_slots (
    slot INTEGER PRIMARY KEY CHECK (slot IN (1,2)),
    lease_token UUID,
    lease_until TIMESTAMPTZ
);
INSERT INTO market.intraday_reference_provider_slots(slot) VALUES(1),(2);

CREATE FUNCTION market.consume_intraday_reference_budget(p_user UUID,p_now TIMESTAMPTZ)
RETURNS BOOLEAN LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    v_events TIMESTAMPTZ[];
BEGIN
    IF auth.uid() IS DISTINCT FROM p_user OR NOT EXISTS (
        SELECT 1 FROM identity.tenant_members m JOIN identity.tenants t ON t.id=m.tenant_id
        WHERE m.user_id=p_user AND m.status='ACTIVE' AND t.status='ACTIVE'
          AND m.tenant_id::text=(NULLIF(current_setting('request.jwt.claims',true),'')::jsonb->>'tenant_id')
    ) THEN
        RAISE EXCEPTION 'intraday refresh requires the current active member' USING ERRCODE='42501';
    END IF;
    INSERT INTO market.intraday_reference_request_budgets(user_id) VALUES(p_user)
        ON CONFLICT(user_id) DO NOTHING;
    SELECT accepted_at INTO v_events FROM market.intraday_reference_request_budgets
        WHERE user_id=p_user FOR UPDATE;
    SELECT coalesce(array_agg(e ORDER BY e),'{}'::timestamptz[]) INTO v_events
        FROM unnest(v_events) e WHERE e>p_now-INTERVAL '60 seconds';
    IF cardinality(v_events)>=12 OR (
        SELECT count(*) FROM unnest(v_events) e WHERE e>p_now-INTERVAL '10 seconds'
    )>=4 THEN
        RETURN FALSE;
    END IF;
    UPDATE market.intraday_reference_request_budgets
        SET accepted_at=array_append(v_events,p_now) WHERE user_id=p_user;
    RETURN TRUE;
END;
$$;

REVOKE ALL ON reference.fund_intraday_reference_links,
    reference.market_calendar_confirmations,market.intraday_reference_quotes,
    market.intraday_reference_refresh_state,market.intraday_reference_request_budgets,
    market.intraday_reference_provider_slots
    FROM PUBLIC,authenticated,wealthsail_api,wealthsail_worker;
GRANT SELECT ON reference.fund_intraday_reference_links,reference.market_calendar_confirmations
    TO wealthsail_api,wealthsail_worker;
GRANT INSERT,UPDATE ON reference.fund_intraday_reference_links,reference.market_calendar_confirmations
    TO wealthsail_worker;
GRANT SELECT,INSERT,UPDATE ON market.intraday_reference_quotes,market.intraday_reference_refresh_state
    TO wealthsail_api,wealthsail_worker;
GRANT SELECT,UPDATE ON market.intraday_reference_provider_slots
    TO wealthsail_api,wealthsail_worker;
REVOKE ALL ON FUNCTION market.consume_intraday_reference_budget(UUID,TIMESTAMPTZ)
    FROM PUBLIC,authenticated,wealthsail_api,wealthsail_worker;
GRANT EXECUTE ON FUNCTION market.consume_intraday_reference_budget(UUID,TIMESTAMPTZ)
    TO wealthsail_api;

COMMENT ON TABLE reference.fund_intraday_reference_links IS
    'Verified public fund-to-ETF/index reference identity; never official fund NAV.';
COMMENT ON TABLE market.intraday_reference_quotes IS
    'Public display facts only. No user identity, holdings, research or trading triggers.';
COMMENT ON TABLE reference.market_calendar_confirmations IS
    'Source-confirmed sessions; a trading_calendars row alone is not proof of an open session.';
