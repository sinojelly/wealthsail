BEGIN;

CREATE TABLE research.ai_chat_dispatches (
    id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES identity.tenants(id) ON DELETE CASCADE,
    user_id UUID NOT NULL REFERENCES identity.profiles(id) ON DELETE CASCADE,
    client_request_id TEXT NOT NULL CHECK (length(client_request_id) BETWEEN 1 AND 80),
    request_digest TEXT NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    route JSONB NOT NULL CHECK (jsonb_typeof(route)='object'),
    status TEXT NOT NULL DEFAULT 'RUNNING'
        CHECK (status IN ('RUNNING','SUCCEEDED','FAILED','INCOMPLETE','UNCERTAIN','CANCELLED')),
    error_code TEXT CHECK (error_code ~ '^[A-Z][A-Z0-9_]{0,79}$'),
    started_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp(),
    finished_at TIMESTAMPTZ,
    UNIQUE (tenant_id,user_id,client_request_id),
    CHECK ((status='RUNNING') = (finished_at IS NULL))
);

ALTER TABLE research.ai_chat_dispatches ENABLE ROW LEVEL SECURITY;
ALTER TABLE research.ai_chat_dispatches FORCE ROW LEVEL SECURITY;

CREATE POLICY ai_chat_dispatch_owner ON research.ai_chat_dispatches TO wealthsail_api
    USING (
        tenant_id::text=(NULLIF(current_setting('request.jwt.claims',true),'')::jsonb->>'tenant_id')
        AND user_id=auth.uid()
        AND identity.is_tenant_member(tenant_id)
    );

REVOKE ALL ON research.ai_chat_dispatches FROM PUBLIC,authenticated;
GRANT SELECT ON research.ai_chat_dispatches TO wealthsail_api;
GRANT INSERT (id,tenant_id,user_id,client_request_id,request_digest,route)
    ON research.ai_chat_dispatches TO wealthsail_api;
GRANT UPDATE (status,error_code,finished_at) ON research.ai_chat_dispatches TO wealthsail_api;

COMMIT;
