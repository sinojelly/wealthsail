-- Public product metadata discovery is independent of market hours and reports.
CREATE TABLE reference.fund_reference_mapping_jobs (
    fund_code TEXT PRIMARY KEY CHECK (fund_code ~ '^[0-9]{6}$'),
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING','RUNNING','READY','NO_REFERENCE','RETRY')),
    next_check_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp(),
    lease_token UUID,
    lease_until TIMESTAMPTZ,
    last_attempt_at TIMESTAMPTZ,
    reason_code TEXT,
    source_uri TEXT,
    source_name TEXT,
    evidence JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(evidence)='object'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp()
);

CREATE INDEX fund_reference_mapping_due
    ON reference.fund_reference_mapping_jobs(next_check_at,fund_code);

CREATE FUNCTION reference.request_fund_reference_mappings(p_codes TEXT[],p_now TIMESTAMPTZ)
RETURNS VOID LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF auth.uid() IS NULL OR NOT EXISTS (
        SELECT 1 FROM identity.tenant_members m JOIN identity.tenants t ON t.id=m.tenant_id
        WHERE m.user_id=auth.uid() AND m.status='ACTIVE' AND t.status='ACTIVE'
          AND m.tenant_id::text=(NULLIF(current_setting('request.jwt.claims',true),'')::jsonb->>'tenant_id')
    ) THEN
        RAISE EXCEPTION 'reference lookup requires the current active member' USING ERRCODE='42501';
    END IF;
    IF p_codes IS NULL OR cardinality(p_codes) NOT BETWEEN 1 AND 32 OR EXISTS (
        SELECT 1 FROM unnest(p_codes) c WHERE c IS NULL OR c !~ '^[0-9]{6}$'
    ) THEN
        RAISE EXCEPTION 'expected 1-32 fund codes' USING ERRCODE='22023';
    END IF;
    INSERT INTO reference.fund_reference_mapping_jobs AS j(fund_code,next_check_at,updated_at)
    SELECT DISTINCT c,p_now,p_now FROM unnest(p_codes) c ORDER BY c
    ON CONFLICT(fund_code) DO UPDATE
    SET status='PENDING',next_check_at=p_now,updated_at=p_now
    WHERE j.next_check_at<=p_now AND (j.lease_until IS NULL OR j.lease_until<=p_now);
END;
$$;

REVOKE ALL ON reference.fund_reference_mapping_jobs FROM PUBLIC,authenticated,wealthsail_api,wealthsail_worker;
GRANT SELECT ON reference.fund_reference_mapping_jobs TO wealthsail_api;
GRANT SELECT,INSERT,UPDATE ON reference.fund_reference_mapping_jobs TO wealthsail_worker;
-- Bootstrap only reads public fund codes from existing user scopes; the queue
-- stores no user/account identity and produces no reports or private notices.
GRANT SELECT ON research.fund_watch_preferences,identity.watchlist,research.study_tracks TO wealthsail_worker;
REVOKE ALL ON FUNCTION reference.request_fund_reference_mappings(TEXT[],TIMESTAMPTZ)
    FROM PUBLIC,authenticated,wealthsail_api,wealthsail_worker;
GRANT EXECUTE ON FUNCTION reference.request_fund_reference_mappings(TEXT[],TIMESTAMPTZ) TO wealthsail_api;

COMMENT ON TABLE reference.fund_reference_mapping_jobs IS
    'Durable public fund metadata queue, no holdings or tenant identifiers. Third-party profile evidence is not official fund NAV.';
