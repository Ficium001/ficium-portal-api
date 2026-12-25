# =============================================================================
# ficium-portal-api — Configuration
# =============================================================================

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", case_sensitive=False, extra="ignore")

    env:     str = "production"
    # Banks may make test requests (core/test_requests.py). Off unless this environment says so.
    test_requests: bool = False
    version: str = "0.1.0"

    # ── Database ──────────────────────────────────────────────
    # SaaS: Supabase transaction pooler (port 6543, not 5432)
    # Use: postgresql://postgres.[ref]:[password]@aws-0-*.pooler.supabase.com:6543/postgres
    database_url:        str = Field(..., description="Portal Postgres DSN")
    db_pool_max:         int = 10       # connections for the whole process (core/db.py)
    # TLS to the Portal DB. Without a CA the connection is encrypted but the server is not
    # authenticated (sslmode=require). Set DB_SSL_ROOT_CERT to Supabase's CA (Dashboard >
    # Database > SSL configuration > Download certificate): either the PEM text itself or a
    # file path. The connection then uses verify-full. DB_SSLMODE overrides the mode
    # (verify-full | verify-ca | require); leave it empty unless verify-full is refused.
    db_ssl_root_cert:    str = Field(default="", description="Supabase CA: PEM text or path")
    db_sslmode:          str = Field(default="", description="TLS mode override")

    # ── Cross-project: Ficium App database (marketplace pool) ──
    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_db_url(cls, v: str) -> str:
        """
        Ensure the DSN uses the plain postgresql:// scheme (psycopg2).
        Strip asyncpg/psycopg2 driver prefixes if present.
        """
        if not isinstance(v, str):
            return v
        v = v.replace("postgresql+asyncpg://", "postgresql://")
        v = v.replace("postgresql+psycopg2://", "postgresql://")
        return v

    # ── Auth: Keycloak is the only token issuer (ADR 0008; ficium-auth retired 11 Dec 2026)
    jwks_cache_ttl:  int = 3600
    # Clock skew allowed on exp/iat/nbf. Keycloak and this service run on different hosts;
    # with zero leeway a token minted a few ms "in the future" is refused ("not yet valid (iat)").
    jwt_leeway_seconds: int = 5
    # Keycloak's clock has run ahead of ours by more than the 5 s leeway (21 Dec 2026).
    # 'Issued at' in the future proves nothing on its own (expiry is what limits a token),
    # so it gets a wider bound; anything further ahead is still refused as nonsense.
    jwt_max_future_iat_seconds: int = 120

    # Bank realm. Empty = no bank token is accepted (every request 401).
    # e.g. https://identity-uat.ficium.net/realms/ficium
    keycloak_issuer:   str = ""
    keycloak_audience: str = "ficium-portal-api"
    keycloak_jwks_url: str = ""   # default: {issuer}/protocol/openid-connect/certs
    # A bank token must show the authenticator-app code (amr "otp"), stamped by the
    # realm's "bank browser" flow (ficium-identity scripts/apply-bank-mfa.sh). Keycloak
    # enforces MFA at sign-in; this refuses a token from any path that skipped it.
    keycloak_require_otp: bool = True
    # With one realm per bank (ADR 0009) a bank may choose a passkey instead: either marker
    # proves the second factor ("otp" authenticator code, "hwk" passkey).

    # ── Keycloak staff realm, for the admin command channel only (ADR 0008 step 3) ──
    # A staff token is accepted as X-Ficium-Actor only from this realm, from the
    # portal-admin site's client (azp), with a passkey (amr "hwk"), for a verified
    # staff email. The bank realm above is never trusted on that channel. Empty = off.
    keycloak_staff_issuer:   str = ""    # https://identity-uat.ficium.net/realms/ficium-staff
    keycloak_staff_audience: str = "ficium-admin-portal-api"
    keycloak_staff_client:   str = "ficium-admin-portal"
    staff_email_domains:     str = "ficium.net"

    # ── Bank users' logins live in Keycloak (core/identity.py) ────────────────
    # Created, reset and disabled through the service client below; people set their
    # own password from an emailed link.
    # Keycloak's PRIVATE address: the admin API never goes through Cloudflare (its
    # /admin paths sit behind Access) and never leaves Railway's network.
    keycloak_internal_url: str = ""            # e.g. http://ficium-identity.railway.internal:8080
    keycloak_realm: str = "ficium"
    keycloak_provisioner_client_id: str = "ficium-provisioner"
    keycloak_provisioner_secret: str = ""      # Doppler; service-account client, manage-users only
    keycloak_login_client_id: str = "ficium-portal"   # the app the set-password email returns to
    keycloak_action_lifespan_s: int = 86400    # how long a set-password link works (24 h)

    # ── One realm per bank (ADR 0009, core/realms.py) ─────────────────────────
    # Each bank's realm `bank-<slug>` is created by this master-realm client, which may only
    # create realms (Keycloak then makes it admin of the realms it created, nothing else).
    keycloak_realm_admin_client_id: str = "ficium-realm-admin"
    keycloak_realm_admin_secret: str = ""      # Doppler
    # Roots of the per-realm client secrets: HMAC-SHA256(root, realm). The Worker holds the
    # portal root too (KC_CLIENT_SECRET_ROOT); nothing per bank is stored anywhere.
    keycloak_portal_client_root: str = ""      # Doppler, shared with the portal Worker
    keycloak_provisioner_root: str = ""        # Doppler, portal-api only
    # A bank's portal address; {slug} is the bank's address part (institution.portal_slug).
    bank_portal_url_template: str = "https://{slug}.portal-uat.ficium.net"
    # Email for bank realms (Keycloak never returns a saved SMTP password, so new realms
    # get it from here). Resend SMTP.
    keycloak_smtp_host: str = ""
    keycloak_smtp_port: int = 465
    keycloak_smtp_from: str = "noreply@ficium.net"
    keycloak_smtp_user: str = "resend"
    keycloak_smtp_password: str = ""           # Doppler

    # ── Server-to-server ──────────────────────────────────────
    # No secret is shared with the borrower app. The two sides talk only through the
    # integration contract below, each direction signed with its own key.

    # ── Integration contract v1 (ficium-integration) ─────────────
    # Inbound: borrower -> institution events, verified with B2I keys.
    # Comma-separated so a rotation can accept old and new keys at once.
    integration_b2i_verify_keys: str = Field(
        default="", description="B2I_SIGNING_KEY(s), comma-separated"
    )
    # Outbound: institution -> borrower events, signed with the I2B key and
    # POSTed to the borrower side's inbound endpoint.
    integration_i2b_signing_key: str = Field(default="", description="I2B_SIGNING_KEY")
    integration_peer_url: str = Field(default="", description="Borrower side inbound events URL")
    integration_dispatch_interval_s: float = 10.0

    # Step 5: the synchronous acceptance call (POST /integration/v1/acceptances). OFF by default.
    # It has its OWN key, separate from the event keys, so a leaked event key cannot accept bids.
    integration_acceptance_enabled: bool = False
    # Contract 1.5: borrower document uploads (POST /integration/v1/deal-documents/uploads).
    # Same caller and keys as the acceptance call. OFF by default.
    integration_documents_enabled: bool = False
    # This API's public https origin, e.g. https://portal-api-uat.ficium.net.
    # Used to build upload_url (contract 1.6: an interface endpoint, never storage).
    integration_public_base_url: str = Field(default="", description="INTEGRATION_PUBLIC_BASE_URL")
    integration_acceptance_verify_keys: str = Field(
        default="", description="ACCEPT_SIGNING_KEY(s), comma-separated"
    )

    @property
    def integration_acceptance_keys(self) -> list[bytes]:
        raw = self.integration_acceptance_verify_keys.split(",")
        return [k.strip().encode() for k in raw if k.strip()]

    # ── Admin command channel (/internal/admin/v1). The admin site signs every call with
    #    ADMIN_PORTAL_SIGNING_KEY; these are the verify keys (comma-separated: rotation).
    #    Empty = channel OFF (503). The caller must also present a Keycloak staff-realm
    #    token (passkey) from the portal-admin site.
    admin_command_verify_keys: str = Field(default="", description="admin site signing key(s)")
    platform_institution_id: str = "00000000-0000-0000-0000-000000000001"

    @property
    def admin_command_keys(self) -> list[bytes]:
        return [k.strip().encode() for k in self.admin_command_verify_keys.split(",") if k.strip()]


    # ── Institution onboarding (KJ 2026-11-13: the portal is restrictive, SaaS-like).
    #    An institution APPLIES (/access-requests); after the contract two Ficium admins
    #    provision it (institution.provision, four-eyes). There is no self-registration:
    #    /auth/register and /auth/provision-member were removed on 2026-11-14.
    # Where the PUBLIC application form and its confirmation page live: the borrower site, not
    # the portal (the portal is restrictive: sign-in for provisioned users only). Environment,
    # never code: this service never hard-codes the borrower app's address
    # (tests/test_no_direct_link.py). Unset = link to the portal (previous behaviour).
    # The public site reaches /access-requests through its own same-origin proxy, so the browser
    # never calls this API cross-origin and allowed_origins stays portal-only.
    portal_public_url:          str = "https://ficium-portal.vercel.app"
    public_site_url:            str = ""   # PUBLIC_SITE_URL
    access_request_verify_ttl:  int = 86400        # confirmation link, 24 h
    # Optional: Ficium ops mailbox told when a confirmed application arrives. Empty = off.
    access_request_notify_email: str = ""

    # ── Scheduled maintenance inside the API (replaces the GitHub cron, which had no secret and
    #    only ran every 3-4 h). OFF by default: turning it on is an operator decision.
    maintenance_close_expired_enabled: bool = False
    maintenance_interval_s: float = 300.0

    # ── Approval / e-sign outbox -> portal notifications, plus the SLA and expiry sweeps
    #    (app/core/approval_outbox.py). Only writes notifications and the engine's own
    #    overdue transitions; safe with several replicas.
    approval_outbox_enabled: bool = True
    approval_outbox_interval_s: float = 60.0

    # ── Webhook queue -> banks' endpoints (app/core/webhooks.py). Off = events are stored and
    #    wait; safe with several replicas.
    webhook_queue_enabled: bool = True

    # ── Encrypts the signing secrets kept in the database (app/core/sealed.py). Base64 of 32
    #    random bytes; comma separated while changing it, the new one first. Doppler.
    secrets_key: str = Field(default="", description="SECRETS_KEY")

    # ── Autobid engine (app/core/autobid_engine.py). Global kill switch; each bank still has
    #    to be licensed (AUTOBID) and switch autobid on with four eyes before anything happens.
    autobid_engine_enabled: bool = True

    @property
    def integration_inbound_keys(self) -> list[bytes]:
        raw = self.integration_b2i_verify_keys.split(",")
        return [k.strip().encode() for k in raw if k.strip()]

    @property
    def integration_outbound_enabled(self) -> bool:
        return bool(self.integration_i2b_signing_key and self.integration_peer_url)

    # ── CORS ──────────────────────────────────────────────────
    # Portal front ends only. The borrower app is not an allowed browser origin: it reaches
    # this side only through the integration contract, server to server.
    allowed_origins:      str = "https://ficium-portal.vercel.app,https://portal.ficium.net"
    # Portal deployments (incl. previews) and ficium.net. The old pattern also matched
    # ficium*.vercel.app, i.e. the borrower app and its previews.
    allowed_origin_regex: str = (
        r"^https://(ficium-portal[a-z0-9.\-]*\.vercel\.app|[a-z0-9.\-]*\.ficium\.net)$"
    )

    # ── The edge ──────────────────────────────────────────────
    # Believe Cloudflare's CF-Connecting-IP. True only while the Cloudflare Tunnel is the sole
    # way in (no public domain on the service): see core/client_ip.py.
    trust_cf_connecting_ip: bool = False
    # Redis for the rate limits (core/ratelimit.py), needed once this service runs in more than one
    # copy: redis://:password@host:6379/0. Empty = each copy counts on its own.
    rate_limit_store_url: str = ""
    # GET /metrics answers only to "Authorization: Bearer <this>". Empty = closed.
    metrics_token: str = ""

    # ── Deployment ────────────────────────────────────────────
    # The one bank this copy serves, by its address part, e.g. "mcb" (core/cell.py). Empty = the
    # banks share this copy and its database.
    cell_bank:        str = Field(default="", pattern=r"^([a-z][a-z0-9-]{1,28}[a-z0-9])?$")
    deployment_model: str = "saas"
    log_level:        str = "INFO"


settings = Settings()  # type: ignore[call-arg]
