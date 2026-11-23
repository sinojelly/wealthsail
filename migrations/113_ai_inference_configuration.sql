BEGIN;

CREATE TABLE research.ai_inference_bindings (
    tenant_id UUID NOT NULL REFERENCES identity.tenants(id) ON DELETE CASCADE,
    scope_kind TEXT NOT NULL CHECK (scope_kind IN ('PERSONAL','TENANT')),
    scope_id UUID NOT NULL,
    owner_user_id UUID REFERENCES identity.profiles(id) ON DELETE CASCADE,
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    mode TEXT NOT NULL DEFAULT 'CODEX_CLI' CHECK (mode IN ('CODEX_CLI','API_KEY')),
    profile_revision BIGINT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY (tenant_id,scope_kind,scope_id),
    CHECK (
        (scope_kind='PERSONAL' AND owner_user_id IS NOT NULL AND scope_id=owner_user_id)
        OR (scope_kind='TENANT' AND owner_user_id IS NULL AND scope_id=tenant_id)
    ),
    CHECK (mode <> 'API_KEY' OR profile_revision IS NOT NULL)
);

CREATE TABLE research.ai_inference_credentials (
    tenant_id UUID NOT NULL,
    scope_kind TEXT NOT NULL,
    scope_id UUID NOT NULL,
    credential_revision BIGINT NOT NULL CHECK (credential_revision > 0),
    provider_code TEXT NOT NULL CHECK (provider_code IN ('openai','deepseek')),
    ciphertext BYTEA NOT NULL CHECK (octet_length(ciphertext) BETWEEN 29 AND 1052),
    revoked_at TIMESTAMPTZ,
    PRIMARY KEY (tenant_id,scope_kind,scope_id,credential_revision),
    UNIQUE (tenant_id,scope_kind,scope_id,credential_revision,provider_code),
    FOREIGN KEY (tenant_id,scope_kind,scope_id)
        REFERENCES research.ai_inference_bindings(tenant_id,scope_kind,scope_id) ON DELETE CASCADE
);

CREATE TABLE research.ai_inference_profiles (
    tenant_id UUID NOT NULL,
    scope_kind TEXT NOT NULL,
    scope_id UUID NOT NULL,
    profile_revision BIGINT NOT NULL CHECK (profile_revision > 0),
    provider_code TEXT NOT NULL CHECK (provider_code IN ('openai','deepseek')),
    model_id TEXT NOT NULL CHECK (length(model_id) BETWEEN 1 AND 120),
    params JSONB NOT NULL CHECK (jsonb_typeof(params)='object'),
    credential_revision BIGINT NOT NULL CHECK (credential_revision > 0),
    PRIMARY KEY (tenant_id,scope_kind,scope_id,profile_revision),
    FOREIGN KEY (tenant_id,scope_kind,scope_id)
        REFERENCES research.ai_inference_bindings(tenant_id,scope_kind,scope_id) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id,scope_kind,scope_id,credential_revision,provider_code)
        REFERENCES research.ai_inference_credentials
        (tenant_id,scope_kind,scope_id,credential_revision,provider_code)
);

ALTER TABLE research.ai_inference_bindings
    ADD CONSTRAINT ai_inference_current_profile
    FOREIGN KEY (tenant_id,scope_kind,scope_id,profile_revision)
    REFERENCES research.ai_inference_profiles(tenant_id,scope_kind,scope_id,profile_revision);

ALTER TABLE research.ai_inference_bindings ENABLE ROW LEVEL SECURITY;
ALTER TABLE research.ai_inference_bindings FORCE ROW LEVEL SECURITY;
ALTER TABLE research.ai_inference_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE research.ai_inference_profiles FORCE ROW LEVEL SECURITY;
ALTER TABLE research.ai_inference_credentials ENABLE ROW LEVEL SECURITY;
ALTER TABLE research.ai_inference_credentials FORCE ROW LEVEL SECURITY;

CREATE POLICY ai_inference_binding_scope ON research.ai_inference_bindings
    TO wealthsail_api
    USING (
        tenant_id::text=(NULLIF(current_setting('request.jwt.claims',true),'')::jsonb->>'tenant_id')
        AND (
            (scope_kind='PERSONAL' AND owner_user_id=auth.uid() AND identity.is_tenant_member(tenant_id))
            OR (scope_kind='TENANT' AND identity.has_tenant_role(tenant_id,ARRAY['OWNER','ADMIN']))
        )
    );

CREATE POLICY ai_inference_profile_scope ON research.ai_inference_profiles
    TO wealthsail_api
    USING (
        EXISTS (
            SELECT 1 FROM research.ai_inference_bindings b
            WHERE (b.tenant_id,b.scope_kind,b.scope_id) =
                (ai_inference_profiles.tenant_id,ai_inference_profiles.scope_kind,ai_inference_profiles.scope_id)
        )
    );

CREATE POLICY ai_inference_credential_scope ON research.ai_inference_credentials
    TO wealthsail_api
    USING (
        EXISTS (
            SELECT 1 FROM research.ai_inference_bindings b
            WHERE (b.tenant_id,b.scope_kind,b.scope_id) =
                (ai_inference_credentials.tenant_id,ai_inference_credentials.scope_kind,ai_inference_credentials.scope_id)
        )
    );

REVOKE ALL ON research.ai_inference_bindings,research.ai_inference_profiles,
    research.ai_inference_credentials FROM PUBLIC,authenticated;
GRANT SELECT,INSERT ON research.ai_inference_bindings,research.ai_inference_profiles,
    research.ai_inference_credentials TO wealthsail_api;
GRANT UPDATE (mode,revision,profile_revision,updated_at) ON research.ai_inference_bindings TO wealthsail_api;
GRANT UPDATE (revoked_at) ON research.ai_inference_credentials TO wealthsail_api;
GRANT SELECT ON research.ai_inference_bindings,research.ai_inference_profiles,
    research.ai_inference_credentials TO wealthsail_worker;

CREATE TABLE research.ai_inference_egress_policies (
    tenant_id UUID NOT NULL REFERENCES identity.tenants(id) ON DELETE CASCADE,
    provider_code TEXT NOT NULL CHECK (provider_code IN ('openai','deepseek')),
    purpose TEXT NOT NULL CHECK (purpose='REPORT'),
    revision BIGINT NOT NULL CHECK (revision > 0),
    allow_private_context BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (tenant_id,provider_code,purpose)
);

ALTER TABLE research.ai_inference_egress_policies ENABLE ROW LEVEL SECURITY;
ALTER TABLE research.ai_inference_egress_policies FORCE ROW LEVEL SECURITY;

CREATE POLICY ai_inference_egress_read ON research.ai_inference_egress_policies
    FOR SELECT TO wealthsail_api
    USING (
        tenant_id::text=(NULLIF(current_setting('request.jwt.claims',true),'')::jsonb->>'tenant_id')
        AND identity.is_tenant_member(tenant_id)
    );

CREATE POLICY ai_inference_egress_write ON research.ai_inference_egress_policies
    FOR INSERT TO wealthsail_api
    WITH CHECK (
        tenant_id::text=(NULLIF(current_setting('request.jwt.claims',true),'')::jsonb->>'tenant_id')
        AND identity.has_tenant_role(tenant_id,ARRAY['OWNER','ADMIN'])
    );

CREATE POLICY ai_inference_egress_update ON research.ai_inference_egress_policies
    FOR UPDATE TO wealthsail_api
    USING (
        tenant_id::text=(NULLIF(current_setting('request.jwt.claims',true),'')::jsonb->>'tenant_id')
        AND identity.has_tenant_role(tenant_id,ARRAY['OWNER','ADMIN'])
    );

REVOKE ALL ON research.ai_inference_egress_policies FROM PUBLIC,authenticated;
GRANT SELECT,INSERT ON research.ai_inference_egress_policies TO wealthsail_api;
GRANT UPDATE (allow_private_context,revision) ON research.ai_inference_egress_policies TO wealthsail_api;
GRANT SELECT ON research.ai_inference_egress_policies TO wealthsail_worker;

COMMIT;
