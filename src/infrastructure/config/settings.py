from functools import lru_cache
import logging

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import SecretStr

# The base image the workspace runtime is created from is owned by the domain
# (it is part of the runtime configuration that gets fingerprinted), so the
# default here is taken from there rather than restated. Restating it is how the
# built image and the image the API believes it runs drift apart.
from src.domain.workspaces.value_object.runtime_config import (
    DEFAULT_BASE_IMAGE as _DEFAULT_RUNTIME_BASE_IMAGE,
    DEFAULT_BASE_IMAGE_REVISION as _DEFAULT_RUNTIME_BASE_IMAGE_REVISION,
)


logger = logging.getLogger(__name__)


# The only environment names the application supports (see .env.example and
# README). Any other value is rejected at boot so a typo like ``prod`` cannot
# silently disable the production safety checks.
_SUPPORTED_ENVIRONMENTS = frozenset({"development", "production"})
# How the checkout form is presented. ``auto`` (the default) honours what the
# client asks for, so an older SPA keeps getting Stripe's own page while a newer
# one asks for the embedded form — the two can be deployed in either order.
_SUPPORTED_CHECKOUT_UI_MODES = frozenset({"auto", "embedded", "elements", "hosted"})
# The single authoritative ceiling for a single authenticated upload. Every
# per-tier cap defaults to this (and ``validate_settings()`` refuses to start
# if a tier is configured above it), so "what can the store actually accept" is
# expressed in exactly one place rather than repeated per tier.
#
# 5 GiB is also the *single-PUT* ceiling for Backblaze B2 and AWS S3: a
# presigned PUT above it is rejected by the provider, and a real 5 GiB transfer
# outlives a 15-minute URL on ordinary connections. Crossing
# ``MULTIPART_THRESHOLD_BYTES`` therefore switches the session to S3 multipart
# upload (see ``TransferService``), which is what makes this ceiling reachable.
_MAX_UPLOAD_FILE_SIZE_CEILING: int = 5 * 1024 * 1024 * 1024  # 5 GiB

# S3/S3-compatible providers cap a multipart upload at 10 000 parts; exceeding
# it fails only at the END of a multi-gigabyte transfer. ``validate_settings()``
# asserts the configured part size keeps the ceiling under the limit.
_S3_MAX_MULTIPART_PARTS: int = 10_000


class Settings(BaseSettings):

    # Environment: "development" | "production"
    ENVIRONMENT: str = "development"

    # ------------------------------------------------------------------
    # Identity (transform-identity)
    # ------------------------------------------------------------------
    # The API no longer signs or stores credentials. It verifies RS256 access
    # tokens locally through the identity JWKS, and trusts gateway-attested
    # API-key headers only when the shared secret matches.
    IDENTITY_ISSUER: str = "http://localhost:8100"
    # The audience the REST API accepts. Kept separate from the MCP audience: an
    # agent token minted for the MCP resource must not authenticate to account
    # endpoints just because it is valid for this deployment.
    IDENTITY_API_AUDIENCE: str = "transform-api"
    # Fallback list used only when `IDENTITY_API_AUDIENCE` is blank (tests and
    # very old deployments).
    IDENTITY_AUDIENCES: list[str] = ["transform-api"]
    IDENTITY_JWKS_URL: str | None = None
    IDENTITY_INTROSPECTION_URL: str | None = None
    IDENTITY_INTROSPECTION_CLIENT_ID: str | None = None
    IDENTITY_INTROSPECTION_CLIENT_SECRET: SecretStr | None = None
    # The audience accepted for MCP bearer tokens; blank means the MCP resource
    # URL, which identity uses as the RFC 8707 resource indicator.
    IDENTITY_MCP_AUDIENCE: str | None = None
    # Written by the perimeter gateway as `X-Gateway-Auth` after a successful
    # introspection. Never trust `X-Auth-*` without it.
    GATEWAY_SHARED_SECRET: SecretStr | None = None
    # Protects `/internal/*`: transform's purge/folder endpoints and identity's
    # grant-status callbacks.
    INTERNAL_TOKEN: SecretStr | None = None
    TRANSFORM_INTERNAL_BASE_URL: str = "http://localhost:8000"
    # Where transform reaches identity's `/internal/*` endpoints. The gateway
    # denies `/internal/` on the public issuer, so a distinct URL is required
    # whenever a gateway is in front.
    IDENTITY_INTERNAL_BASE_URL: str | None = None
    # Cutover only: accepts old HS256 access tokens until the timestamp passes.
    LEGACY_HS256_SECRET: SecretStr | None = None
    LEGACY_HS256_EXPIRES_AT: str | None = None

    # Keys the transform-local MCP upload/download capability tokens. It is NOT
    # an authentication secret any more: access tokens are signed by
    # transform-identity, and this process only verifies them. Rotating it
    # invalidates outstanding capabilities, not sessions.
    SECRET_KEY: SecretStr
    # Symmetric only, deliberately. `jwt_provider` both SIGNS and VERIFIES with
    # SECRET_KEY, so an asymmetric algorithm could not work at all, and the
    # dangerous value here is `none` — pyjwt accepts it, which would make every
    # token trivially forgeable. The value is validated in `validate_settings`
    # rather than trusted, so a misconfiguration fails the boot instead of
    # silently producing forgeable tokens.
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Run database migrations at startup. Disable in deployments that run
    # migrations as a separate one-shot step to avoid concurrent upgrades.
    RUN_MIGRATIONS: bool = True

    # Largest request body the API will accept, in bytes.
    #
    # The API only ever receives JSON metadata (uploads go straight to object
    # storage through presigned URLs, never through this process), so the real
    # bodies are tiny: a chat message is ≤4 kB, and the largest legitimate one is
    # a multipart-finalise part list (10 000 parts, ~1.5 MB). 4 MiB leaves
    # comfortable headroom above that while still refusing the unbounded body a
    # hostile client would otherwise make uvicorn buffer in memory.
    #
    # Enforced in `RequestBodyLimitMiddleware`, which rejects on the declared
    # `Content-Length` BEFORE the body is read. (A chunked request declares no
    # length, so it is bounded by the per-schema field limits instead — see the
    # middleware's docstring for why that trade-off is deliberate.)
    MAX_REQUEST_BODY_BYTES: int = 4 * 1024 * 1024

    # Redis configuration
    REDIS_URL: SecretStr
    REDIS_CACHE_TTL: int = 86400  # Cache time-to-live in seconds

    # Database configuration
    DATABASE_URL: SecretStr

    # S3 / Object Storage
    BACKBLAZE_ENDPOINT: str
    BACKBLAZE_ACCESS_KEY: SecretStr
    BACKBLAZE_SECRET_KEY: SecretStr
    S3_BUCKET_NAME: str = "transform-convertion-bucket"
    BASE_TARGET_KEY: str
    # TTL for the single-PUT presigned URL (and for small upload sessions).
    # Kept at 15 minutes on purpose: it must stay short enough that a leaked URL
    # is not a lasting write primitive, and it is only used for uploads below
    # MULTIPART_THRESHOLD_BYTES. Uploads at/above that threshold get
    # LARGE_UPLOAD_URL_TTL_MINUTES instead (see the upload limits section).
    UPLOAD_URL_TTL_MINUTES: int = 15
    BACKBLAZE_USE_SSL: bool = False  # False for local Minio (http), True for AWS S3/B2 (https)

    # Encryption
    ENCRYPTION_MASTER_KEY: SecretStr | None = None  # Fernet key for file encryption

    # Stripe
    STRIPE_SECRET_KEY: SecretStr | None = None
    STRIPE_WEBHOOK_SECRET: SecretStr | None = None
    STRIPE_PRICE_PRO: str = "price_pro_monthly"
    STRIPE_PRICE_PRO_PLUS: str = "price_pro_plus_monthly"
    STRIPE_PRICE_ENTERPRISE: str = "price_enterprise_monthly"
    STRIPE_SUCCESS_URL: str = "http://localhost:5173/app/billing?checkout=success"
    STRIPE_CANCEL_URL: str = "http://localhost:5173/app/billing?checkout=cancelled"
    STRIPE_CREDIT_SUCCESS_URL: str = "http://localhost:5173/app/billing?credits=success"
    STRIPE_CREDIT_CANCEL_URL: str = "http://localhost:5173/app/billing?credits=cancelled"
    STRIPE_PORTAL_RETURN_URL: str = "http://localhost:5173/app/billing"
    # Checkout presentation.
    #
    #   "auto"     — honour the mode the client asks for, and behave exactly
    #                as before when it asks for nothing. This is what makes an
    #                API-first rollout safe: an old SPA gets the hosted page
    #                from the new API while the new SPA is still building.
    #   "elements" — always render the Payment Element inside our own page. This
    #                is what the current SPA asks for, because it is the only
    #                in-page mode that can carry the app's dark theme: Stripe's
    #                embedded Checkout accepts background/button/font/shape but
    #                has no theme, rejects a `theme` parameter, and paints its
    #                payment sheet white regardless of `background_color`.
    #   "embedded" — always render Stripe's embedded Checkout page inside our own
    #                page. Kept so an SPA that has not been redeployed still
    #                works; light-only.
    #   "hosted"   — always use Stripe's own page. This is the kill switch:
    #                flip it and restart to undo a bad in-page deploy witho
    #                shipping any code.
    STRIPE_CHECKOUT_UI_MODE: str = "auto"
    # Logo shown by the embedded form. Unset means "derive it from APP_BASE_URL
    # when that is an https origin, otherwise omit it": Stripe fetches this URL
    # server-side, so a localhost value could never resolve.
    STRIPE_CHECKOUT_LOGO_URL: str | None = None

    # ------------------------------------------------------------------
    # Payment grace period
    # ------------------------------------------------------------------
    # How long paid entitlement survives a failed recurring payment, measured in
    # **business days** (Monday–Friday, excluding PAYMENT_GRACE_HOLIDAYS).
    #
    # The rule is a product requirement, not a Stripe setting: Stripe's own
    # retry schedule is mutable in the dashboard and retries the *same* invoice,
    # so it cannot express "at most three business days". The deadline is
    # therefore computed once from the failing invoice's creation instant,
    # persisted on ``user_subscriptions.grace_deadline_at``, and enforced at
    # every entitlement read — never recomputed per delivery, which is what keeps
    # it from being extended by retries or replays.
    PAYMENT_GRACE_BUSINESS_DAYS: int = 3
    #: IANA zone that defines what a "day" is. UTC by default: bills worldwide,
    #: and Stripe timestamps are UTC.
    PAYMENT_GRACE_TIMEZONE: str = "UTC"
    #: Comma-separated ISO dates (``2026-12-25,2026-12-26``) that do not count as
    #: business days. Empty by default — the requirement is weekends-only, and a
    #: holiday calendar is opt-in rather than assumed.
    PAYMENT_GRACE_HOLIDAYS: str = ""
    #: How often the billing worker sweeps expired windows. This is a *ceiling*
    #: on how quickly the stored state converges; entitlement itself is enforced
    #: on read, so a stopped worker cannot extend the window.
    PAYMENT_GRACE_SWEEP_INTERVAL_SECONDS: int = 300

    # Rate Limiting (requests per minute)
    RATE_LIMIT_GUEST: int = 10
    RATE_LIMIT_FREE: int = 30
    RATE_LIMIT_PRO: int = 100
    RATE_LIMIT_PRO_PLUS: int = 200
    RATE_LIMIT_ENTERPRISE: int = 500
    RATE_LIMIT_API_KEY_DEFAULT: int = 1000
    RATE_LIMIT_AUTH: int = 10  # stricter window for login/register/refresh
    # Limit for authenticated (JWT) users — higher than the IP-based free limit
    # so real app usage (many API calls from the SPA) is not throttled.
    RATE_LIMIT_AUTHENTICATED: int = 600

    # CORS
    # ISO 27001 A.8.26: production must use explicit origins; wildcard with
    # credentials is rejected by validation. Default to empty (no CORS).
    # For local dev, include the Vite dev server and the API origin.
    ALLOWED_ORIGINS: list[str] = []

    # Backblaze B2 / S3 bucket CORS allowed origins. These are the SPA origins
    # permitted to make cross-origin PUT (upload) requests directly to object
    # storage. Applied to the bucket at startup when configured.
    S3_CORS_ALLOWED_ORIGINS: list[str] = []

    # Monitoring
    SENTRY_DSN: SecretStr | None = None

    # ------------------------------------------------------------------
    # Transactional email
    # ------------------------------------------------------------------
    # How verification emails leave the process. ``auto`` (the default) picks a
    # real transport as soon as one is configured — Resend when RESEND_API_KEY
    # is set, SMTP when SMTP_HOST is set — and otherwise falls back to the
    # console transport, which logs the message instead of sending it. ``auto``
    # means the feature works out of the box in local development and starts
    # really sending the moment credentials are added, with no extra switch to
    # remember.
    #
    # Accepted values: auto | console | smtp | resend. A value that names a
    # transport whose credentials are missing is a configuration error and is
    # rejected in ``validate_settings()`` rather than silently degrading — an
    # explicit choice must not be quietly ignored. ``auto`` is never rejected,
    # because its whole purpose is to resolve to whatever is available.
    EMAIL_BACKEND: str = "auto"

    # Envelope sender. Must be a domain you control and have verified with your
    # provider, or the provider will reject the send and (for Gmail-class
    # mailboxes) the message lands in spam.
    EMAIL_FROM_ADDRESS: str = "no-reply@example.com"
    EMAIL_FROM_NAME: str = "Transform"
    # Optional Reply-To. Left unset by default: a no-reply sender with a
    # monitored reply-to is a common deliverability pattern, but pointing it at
    # an unmonitored address is worse than omitting it.
    EMAIL_REPLY_TO: str | None = None

    # SMTP transport (EMAIL_BACKEND=smtp). Works with any provider that speaks
    # SMTP — SendGrid, Postmark, Mailgun, Amazon SES, Google Workspace.
    SMTP_HOST: str | None = None
    SMTP_PORT: int = 587
    SMTP_USERNAME: str | None = None
    SMTP_PASSWORD: SecretStr | None = None
    # STARTTLS (upgrade a plaintext connection, port 587) vs implicit TLS
    # (port 465). Exactly one of the two is normally enabled.
    SMTP_USE_STARTTLS: bool = True
    SMTP_USE_SSL: bool = False
    # Bounds a stalled provider so a slow SMTP host cannot pin a request thread.
    SMTP_TIMEOUT_SECONDS: int = 15

    # Resend transport (EMAIL_BACKEND=resend).
    RESEND_API_KEY: SecretStr | None = None
    RESEND_API_URL: str = "https://api.resend.com/emails"
    EMAIL_HTTP_TIMEOUT_SECONDS: int = 15

    # Public origin of the SPA, used to build the links in outbound email
    # (e.g. ``https://transform-web.onrender.com``). Must NOT include a
    # trailing slash or the `/app` suffix — it is joined with a route path.
    APP_BASE_URL: str = "http://localhost:5173"

    # How long a verification link stays valid. Bounded on the low side by how
    # long a user realistically takes to open their inbox, and on the high side
    # by how long a leaked mailbox/URL stays exploitable.
    EMAIL_VERIFICATION_TTL_HOURS: int = 24

    # Minimum gap between two verification emails for the same account. Stops
    # the resend endpoint from being usable as a mail-bomb against a third
    # party's inbox (and from burning the provider's sending quota).
    EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS: int = 60

    # How long a password-reset link stays valid. Materially shorter than the
    # verification link on purpose: a reset token is not an address proof, it
    # is a full account-takeover credential (following it sets a new password
    # with no further authentication), so its exploitable window is kept small.
    PASSWORD_RESET_TTL_MINUTES: int = 60

    # Minimum gap between two reset emails for the same account. Same reasoning
    # as the verification cooldown: without it, `forgot-password` is a mail-bomb
    # aimed at a third party's inbox — and it is unauthenticated, so anyone can
    # aim it.
    PASSWORD_RESET_RESEND_COOLDOWN_SECONDS: int = 60

    # Master switch for the verification gate. When true an unverified account
    # cannot sign in. This exists as an operational safety valve: if the email
    # provider is down or misconfigured, turning this off restores sign-in for
    # a backlog of legitimately-registered users immediately (an env change plus
    # a restart) instead of leaving every new signup locked out until the
    # provider is fixed. Accounts that later verify are unaffected either way.
    EMAIL_VERIFICATION_REQUIRED: bool = True

    # ------------------------------------------------------------------
    # Transactional SMS (phone verification)
    # ------------------------------------------------------------------
    # How phone-verification codes leave the process. ``auto`` (the default)
    # resolves to Twilio as soon as all three credentials are present, and
    # otherwise falls back to the console transport, which logs the message
    # (including the code) instead of sending it.
    #
    # Accepted values: auto | console | twilio. Naming a transport whose
    # credentials are missing is a startup error — an explicit choice must not
    # be quietly downgraded to a log sink, or a deployment that *believes* it is
    # texting users would silently write codes to a log nobody reads. ``auto``
    # is never rejected, because its whole purpose is to resolve to whatever is
    # available; the boot banner says which transport won.
    SMS_BACKEND: str = "auto"

    # Twilio Programmable Messaging (SMS_BACKEND=twilio). The account SID is not
    # secret, but the auth token is, so it is a SecretStr like the other
    # provider credentials.
    TWILIO_ACCOUNT_SID: SecretStr | None = None
    TWILIO_AUTH_TOKEN: SecretStr | None = None
    # The sender in E.164 — either a Twilio number you own or a Messaging
    # Service sender. Omitting it is the most common cause of a 400 from
    # Twilio, so it is required explicitly rather than defaulted.
    TWILIO_FROM_NUMBER: str | None = None
    # Bounds a stalled provider so a slow Twilio API cannot pin a request
    # worker while the user waits for their code.
    SMS_HTTP_TIMEOUT_SECONDS: int = 15

    # How long a verification code stays valid. Bounded on the low side by SMS
    # delivery latency (carrier queues can add minutes) and on the high side by
    # how long a leaked message stays usable.
    PHONE_VERIFICATION_TTL_MINUTES: int = 10

    # Minimum gap between two codes for the same account. Stops the resend
    # endpoint from being an SMS bomb — which costs the operator real money per
    # message, unlike a resend email — and stops it being a probe.
    PHONE_VERIFICATION_RESEND_COOLDOWN_SECONDS: int = 60

    # Failed guesses a code tolerates before it is burned and the user must
    # request a new one. This is the only defence a 6-digit code has against
    # online brute force (~20 bits of entropy), so it is not optional.
    PHONE_VERIFICATION_MAX_ATTEMPTS: int = 5

    # NOTE: there is deliberately NO ``PHONE_VERIFICATION_REQUIRED`` and no
    # sign-in gate on the phone number, unlike email. Email is the
    # account-recovery channel, so proving it is worth a lockout risk; a phone
    # number is not. Gating sign-in on it would create a lockout with no
    # recovery path (the operator's SMS provider going down would lock every
    # user out) and no benefit. Phone verification is opt-in from the settings
    # page. See ``domain/security/enitities/phone_verification.py``.

    # ------------------------------------------------------------------
    # AI assistant ("Transform AI")
    # ------------------------------------------------------------------
    # How the assistant's completions are produced. ``auto`` (the default)
    # resolves to the OpenAI-compatible HTTP transport as soon as AI_API_KEY is
    # set, and otherwise falls back to ``echo`` — a local, no-network backend
    # that answers from a small rule engine. ``auto`` means the assistant is
    # usable out of the box in development and CI (no key, no egress, fully
    # deterministic in tests) and starts calling a real model the moment a key
    # is added, with no extra switch to remember.
    #
    # Accepted values: auto | openai | gemini | echo. Naming a transport whose
    # credentials are missing is a startup error — an explicit choice must not
    # be quietly downgraded to a stub that answers without the model the
    # operator asked for. ``echo`` is never rejected: it is a supported,
    # intentional backend, not a degraded fallback. The boot log names the
    # resolved backend (see the API lifespan).
    #
    # ``gemini`` is Google's Gemini API, reached through its official
    # OpenAI-compatibility endpoint (``AI_GEMINI_BASE_URL``). It is a named
    # backend rather than "just set AI_BASE_URL" so the switch is one line, the
    # base URL cannot be left pointing at OpenAI by accident, and ``/status``
    # reports *which* provider is answering. It reuses the same OpenAI-wire
    # adapter as ``openai`` — Google implements ``POST /chat/completions`` for
    # Gemini, streaming and tool calling included, so a second transport would
    # be the same request written twice.
    AI_BACKEND: str = "auto"

    # Credential for the OpenAI-compatible API. Not required for ``echo``.
    AI_API_KEY: SecretStr | None = None
    # Base URL of an OpenAI-compatible API, WITHOUT a trailing slash. Any
    # provider that implements ``POST /chat/completions`` works (OpenAI,
    # Azure OpenAI, OpenRouter, Together, Groq, vLLM, Ollama, LM Studio).
    AI_BASE_URL: str = "https://api.openai.com/v1"
    # Base URL for the ``gemini`` backend, WITHOUT a trailing slash. This is
    # Google's OpenAI-compatibility endpoint for the Gemini API, so the same
    # adapter and the same tool-calling payload work unchanged. It is a
    # separate setting (not AI_BASE_URL) so ``AI_BACKEND=gemini`` cannot be left
    # pointed at api.openai.com and then fail every turn with a 401.
    AI_GEMINI_BASE_URL: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    AI_MODEL: str = "gpt-4o-mini"

    # Per-level model overrides. The domain maps a tier to a *level*
    # (``standard`` / ``advanced`` / ``priority``, see ``assistant_policy``);
    # these turn a level into the concrete model id to call. A BLANK value
    # falls back to ``AI_MODEL``, which is what keeps a single-model deployment
    # behaving exactly as before — only a deployment that deliberately sets
    # these serves a better model to a better plan.
    #
    #   FREE / GUEST          -> standard -> AI_MODEL_STANDARD
    #   PRO / PREMIUM         -> advanced -> AI_MODEL_ADVANCED
    #   PRO_PLUS / ENTERPRISE -> priority -> AI_MODEL_PRIORITY
    #
    # All three must name models that support tool calling: the assistant is
    # tool-driven, so a model without it cannot list files or start a conversion.
    AI_MODEL_STANDARD: str = ""
    AI_MODEL_ADVANCED: str = ""
    AI_MODEL_PRIORITY: str = ""

    # Generation parameters. A low temperature is deliberate: the assistant's
    # job is to call the right tool with the right arguments, not to be
    # creative, and tool arguments must be stable to be safe.
    AI_MAX_TOKENS: int = 1200
    AI_TEMPERATURE: float = 0.3
    # Bounds a stalled provider so one slow completion cannot pin a request
    # worker for the whole client timeout.
    AI_REQUEST_TIMEOUT_SECONDS: int = 60

    # Hard ceiling on tool round-trips per turn. The agent loop is bounded
    # rather than "until the model stops asking": an unbounded loop is an
    # unbounded provider bill and an unbounded request duration, and the
    # failure mode (a model that keeps calling tools) is exactly the one a
    # loop limit exists to stop.
    AI_MAX_TOOL_ITERATIONS: int = 6
    # How many stored messages are replayed to the model as history. Bounds
    # both the prompt cost and the context the model can be confused by.
    AI_MAX_HISTORY_MESSAGES: int = 20

    # Document-reading limits for the assistant's file tools. The character
    # budget is what actually bounds the prompt; the byte budget is a cheaper,
    # earlier guard so a huge upload is refused before it is read into memory.
    #
    # ⚠️ THIS IS THE SETTING THAT DECIDES WHETHER A DOCUMENT READ FITS THE
    # PROVIDER'S RATE LIMIT, and the two are easy to leave inconsistent.
    # English is roughly 4 characters per token, so the default below is about
    # 12,000 tokens — and a document-reading turn re-sends the whole prompt on
    # every tool iteration (``AI_MAX_TOOL_ITERATIONS``). On a hosted tier whose
    # tokens-per-minute budget is smaller than one prompt (Groq's on-demand
    # free tier is 8,000 TPM), a single large read can NEVER succeed, however
    # many times it is retried. The adapter retries a throttled request, so a
    # brief overshoot recovers by itself; a budget below this value does not.
    # Lower this to fit the plan's TPM, or raise the plan.
    AI_SUMMARY_MAX_INPUT_CHARS: int = 48000
    # Deployment ceiling on one document read, applied as
    # ``min(this, the tier's allowance)`` (see ``assistant_policy``). Keep it at
    # or above the largest plan allowance: a ceiling below that silently caps
    # the paid plans while ``/subscription/plans`` goes on advertising the
    # larger number they are entitled to. Matches the paid-plan value (25 MB).
    AI_MAX_DOCUMENT_BYTES: int = 25 * 1024 * 1024

    # Frontend (SPA) static serving
    # DEPRECATED / NO-OP: the API no longer serves the SPA. The React app is
    # built and hosted as a separate static site (Render static site
    # `transform-web`) and reaches this API cross-origin. The field is retained
    # only so an existing deployment that still sets FRONTEND_DIST_DIR in its
    # environment does not crash the boot (Settings uses `extra="forbid"`); its
    # value is never read. It defaults to None and should not be set.
    FRONTEND_DIST_DIR: str | None = None

    # ------------------------------------------------------------------
    # MCP (AI agent access)
    # ------------------------------------------------------------------
    # Transform exposes a remote MCP server so an authorized AI agent can act
    # on a user's documents. Access is granted through a browser OAuth consent
    # flow and is revocable per application.
    #
    # ``MCP_RESOURCE_URL`` is the PUBLIC URL of the MCP endpoint. It is both the
    # RFC 8707 resource indicator that tokens are bound to and the OAuth issuer
    # identifier, because this service is its own authorization server. Getting
    # it wrong is a security bug (a token minted for another audience would be
    # accepted), so production boot refuses a plaintext or loopback value.
    MCP_ENABLED: bool = True
    MCP_RESOURCE_URL: str | None = None
    #: Lifetime of an MCP access token. Kept short because the token is the
    #: only thing an agent holds; refresh tokens carry the long-lived grant.
    MCP_ACCESS_TOKEN_TTL_MINUTES: int = 60
    MCP_REFRESH_TOKEN_TTL_DAYS: int = 30
    #: PKCE authorization codes are redeemed within seconds of being issued.
    MCP_AUTHORIZATION_CODE_TTL_MINUTES: int = 5
    #: How long a *rotated* refresh token may still be presented.
    #:
    #: Refresh-token rotation is single-use, but a client that retries a request
    #: whose response it never saw (a network timeout, two browser tabs, a
    #: hosted client's own retry) will present the token it still holds. Without
    #: a grace window that replay is `invalid_grant`, and several MCP clients
    #: respond to that by dropping the whole connection. Inside the window the
    #: server mints a fresh pair instead of failing; after it, replay is refused
    #: exactly as before. 0 disables the window.
    MCP_REFRESH_REUSE_GRACE_SECONDS: int = 60
    #: Requests per minute, per (client_id, IP), for the OAuth endpoints.
    #:
    #: These endpoints carry no bearer token, so they would otherwise share the
    #: anonymous per-IP bucket with every other unauthenticated call. Hosted MCP
    #: clients (Claude.ai, ChatGPT, Gemini) call from a small pool of shared
    #: egress addresses, so one IP-keyed bucket would throttle unrelated users
    #: together — and a 429 on a token refresh disconnects the client.
    MCP_OAUTH_RATE_LIMIT: int = 240
    #: How often the API purges expired MCP codes and tokens.
    MCP_HOUSEKEEPING_INTERVAL_SECONDS: int = 3600
    #: Maximum characters a single `read_file_text` page may return.
    MCP_TEXT_PAGE_CHARS: int = 24_000
    #: Maximum bytes read from storage when extracting text from one document.
    MCP_TEXT_EXTRACTION_MAX_BYTES: int = 25 * 1024 * 1024
    #: SPA route that renders the consent screen. Relative to ``APP_BASE_URL``.
    MCP_CONSENT_PATH: str = "/app/authorize"
    #: Largest request body the MCP transport accepts, in bytes.
    #:
    #: Deliberately bigger than ``MAX_REQUEST_BODY_BYTES`` (the REST API's cap):
    #: ``upload_file`` carries its content as base64 inside one JSON-RPC request,
    #: so a 25 MiB file is ~33.4 MiB on the wire. Without this cap the transport
    #: was unbounded — an anonymous-looking client could make the server buffer
    #: an arbitrarily large body before the tool ever saw it.
    MCP_MAX_REQUEST_BODY_BYTES: int = 40 * 1024 * 1024
    #: Largest file an MCP client may deliver through an upload link, in bytes.
    #:
    #: A SEPARATE channel from ``upload_file``: a chat attachment's real bytes
    #: arrive on ``/api/v1/mcp/upload`` as a raw stream, not base64 inside
    #: JSON-RPC. The effective ceiling is ``min(this, the caller's tier cap)``, so
    #: raising this never widens a FREE account's per-file limit — it only lets a
    #: paid tier reach its own cap through this path.
    MCP_ATTACHMENT_MAX_BYTES: int = 100 * 1024 * 1024  # 100 MiB
    #: How long an upload link — and the intent behind it — stays usable.
    #:
    #: Short by design: the capability is a bearer credential for one upload, and
    #: a pending link that outlives the task is only a liability. The intent is
    #: not bound to the access token, so an hourly token refresh does not kill a
    #: pending upload.
    MCP_UPLOAD_LINK_TTL_SECONDS: int = 900  # 15 minutes
    #: Requests per minute for the upload endpoint, keyed by capability
    #: fingerprint (falling back to the client IP when no capability is present).
    #:
    #: NOT the anonymous per-IP bucket: hosted code sandboxes (Claude, ChatGPT
    #: and similar) share a small pool of egress addresses, so an IP-keyed bucket
    #: would throttle unrelated users together. The capability is the right unit
    #: — one link, one uploader.
    MCP_UPLOAD_RATE_LIMIT: int = 60
    #: Whether ``import_file_from_url`` is available.
    #:
    #: OFF by default, deliberately. The tool makes the SERVER fetch a URL the
    #: model chose, which is a server-side request forgery surface. The fetcher
    #: validates the scheme, resolves DNS and refuses private, loopback,
    #: link-local, multicast, reserved and cloud-metadata ranges on every hop, but
    #: an operator should still opt in explicitly.
    MCP_URL_IMPORT_ENABLED: bool = False

    # ------------------------------------------------------------------
    # Upload size limits (bytes)
    # ------------------------------------------------------------------
    # Two INDEPENDENT controls live here, and conflating them is the classic
    # source of "the check said it would fit" bugs:
    #
    #   * ``*_MAX_FILE_SIZE`` is the PER-FILE cap — how large one single file
    #     may be.
    #   * ``TierPolicy.storage_quota_bytes`` is the ACCOUNT quota — how much an
    #     account may hold in total.
    #
    # They are not the same number and neither implies the other. A FREE
    # account has a 5 GiB quota and a 5 GiB per-file cap, so it can legitimately
    # upload ONE 5 GiB file and then nothing more: the next upload fails the
    # quota check, not the size check. That is intended behaviour, not a bug —
    # the upload UI must show the account quota, and the pre-flight/finalize
    # checks in ``FileService`` enforce both.
    MAX_UPLOAD_FILE_SIZE_BYTES: int = _MAX_UPLOAD_FILE_SIZE_CEILING

    # Guest uploads deliberately stay at 50 MB. Guests upload through the
    # unauthenticated guest page (there is no account, no quota and no
    # attribution), so a 5 GiB guest ceiling would hand anonymous callers a
    # free 5 GiB-per-request storage/bandwidth sink. Authenticated uploads
    # through the files page use the per-tier caps below instead.
    GUEST_MAX_FILE_SIZE: int = 50 * 1024 * 1024  # 50 MiB
    # Authenticated per-tier per-file caps. All default to the ceiling; the
    # ENTERPRISE entry exists so it can be raised above the others later
    # without silently inheriting PRO_PLUS's value (the previous aliasing made
    # an ENTERPRISE-specific override impossible to express).
    FREE_MAX_FILE_SIZE: int = _MAX_UPLOAD_FILE_SIZE_CEILING
    PRO_MAX_FILE_SIZE: int = _MAX_UPLOAD_FILE_SIZE_CEILING
    PRO_PLUS_MAX_FILE_SIZE: int = _MAX_UPLOAD_FILE_SIZE_CEILING
    ENTERPRISE_MAX_FILE_SIZE: int = _MAX_UPLOAD_FILE_SIZE_CEILING

    # A declared file size at or above this uses S3 multipart upload (presigned
    # part URLs minted in batches); below it the session keeps the simple
    # single-PUT presigned URL. This mirrors ``S3 TransferManager``'s default
    # threshold and keeps the proven single-request path — which every existing
    # client and the whole guest flow already use — for the common case.
    MULTIPART_THRESHOLD_BYTES: int = 100 * 1024 * 1024  # 100 MiB
    # Size of each multipart part. S3 requires >= 5 MiB for every part except
    # the last, so 64 MiB is comfortably legal, and it keeps the number of
    # parts for the 5 GiB ceiling at 80 (well under the 10 000-part limit).
    # Larger parts mean fewer requests but a coarser resume granularity and
    # more memory held per part in the browser.
    MULTIPART_PART_SIZE_BYTES: int = 64 * 1024 * 1024  # 64 MiB

    # How long a multipart *session* and its part URLs stay usable. A 5 GiB
    # transfer outlives 15 minutes on ordinary consumer connections, and an
    # expired presigned URL mid-transfer is indistinguishable from a network
    # fault to the user (the browser reports a failed request, not "your URL
    # expired"), so large uploads get a materially longer window. Part URLs are
    # minted in batches, so the window only has to cover one batch plus the
    # completion call, not the whole transfer — but the session itself must
    # outlive the transfer, hence the same value for both.
    LARGE_UPLOAD_URL_TTL_MINUTES: int = 120

    # Worker
    WORKER_CONSUMER_GROUP: str = "conversion-workers"
    WORKER_BATCH_SIZE: int = 10
    """Batch size for worker queue consumption. Larger batches reduce queue overhead but increase memory usage."""
    WORKER_CONVERSION_TIMEOUT: int = 600  # 10 minutes
    QUEUE_STREAM_PREFIX: str = ""
    """Namespace for every Redis stream/queue key (default: none).

    Development and production share ONE Redis instance, so without a prefix a
    single consumer group competes for every message: a job created in one
    environment can be executed by a worker bound to the other environment's
    database. That fails silently — the worker converts, uploads, ACKs and logs
    success while the owning database's row never advances (the status UPDATE
    matches no row and raises nothing), and credits are consumed against the
    wrong environment's account.

    Set to e.g. ``dev:`` in a development ``.env`` so dev publishes and
    consumes ``dev:conversion_jobs:*`` while production keeps the unprefixed
    names. Leave EMPTY in production: an empty prefix reproduces the original
    stream names exactly, so this setting is a no-op there.
    """

    # Cleanup worker (guest data retention)
    CLEANUP_INTERVAL_SECONDS: int = 6 * 60 * 60  # every 6 hours
    GUEST_JOB_RETENTION_HOURS: int = 24          # ownerless conversion jobs
    GUEST_FILE_RETENTION_HOURS: int = 24         # guest uploads with expires_at
    TEMP_FILE_RETENTION_HOURS: int = 1           # temp/ prefix objects
    JOB_ARCHIVE_AFTER_DAYS: int = 30             # full job history retention

    # ------------------------------------------------------------------
    # Cloud workspaces (persistent Python runtimes)
    # ------------------------------------------------------------------
    # Where a workspace runtime actually runs. ``docker`` is the only provider
    # implemented; the setting exists so a managed sandbox adapter can be added
    # without a code change at every call site. An unknown value is a
    # configuration error rather than a silent fall back to Docker, because a
    # deployment that asked for a different isolation model and quietly got
    # containers instead is a security surprise.
    #
    # NOTE (deployment): the API container on Render cannot reach a Docker
    # daemon, so runtimes are created by the workspace WORKER, which runs where
    # the daemon is. See docs/cloud-workspaces.md.
    WORKSPACE_RUNTIME_PROVIDER: str = "docker"
    # The versioned base image the runtime is created from. Defaults are taken
    # from the domain's runtime configuration so the image that is built and the
    # image the API believes it runs cannot drift apart.
    WORKSPACE_RUNTIME_BASE_IMAGE: str = (
        f"{_DEFAULT_RUNTIME_BASE_IMAGE}:{_DEFAULT_RUNTIME_BASE_IMAGE_REVISION}"
    )
    # Namespace for the durable volume / container / snapshot names per workspace.
    WORKSPACE_RUNTIME_VOLUME_PREFIX: str = "transform-ws-state-"
    WORKSPACE_RUNTIME_CONTAINER_PREFIX: str = "transform-ws-rt-"
    WORKSPACE_RUNTIME_SNAPSHOT_REPOSITORY: str = "transform-ws-env"
    # Outbound network policy for executed code. ENFORCED by the container's
    # network topology — never by a flag that nothing applies.
    #
    #   none         (default) the runtime is created with no network at all
    #                (``network_mode: none``). Genuinely enforced by Docker, and
    #                not bypassable from inside because the container runs with
    #                all capabilities dropped and ``no-new-privileges`` — so it
    #                cannot bring an interface up or alter its own rules.
    #                CONSEQUENCE: dependency installation is impossible, so
    #                ``uv`` project operations are refused with a clear message.
    #   proxy        the runtime is attached ONLY to an operator-provided
    #                internal network (WORKSPACE_RUNTIME_PROXY_NETWORK), and the
    #                proxy variables below are injected. The sandbox can reach
    #                nothing but the proxy; the proxy decides what leaves. This
    #                is the only mode that is both useful and defensible, and it
    #                requires running that proxy — see docs/cloud-workspaces.md.
    #   unrestricted the runtime keeps the default bridge network. NOT SAFE for
    #                untrusted code (the container can reach any routable
    #                address, including cloud metadata endpoints). Explicit
    #                opt-in only, and the API logs a warning at boot whenever it
    #                is selected.
    WORKSPACE_RUNTIME_EGRESS: str = "none"
    #: Name of the operator's internal (``internal: true``) Docker network that
    #: carries proxy traffic. Required by ``WORKSPACE_RUNTIME_EGRESS=proxy``.
    WORKSPACE_RUNTIME_PROXY_NETWORK: str | None = None
    #: Proxy endpoint injected into a ``proxy``-mode runtime, e.g.
    #: ``http://transform-egress-proxy:3128``. Injected as ``HTTP_PROXY``,
    #: ``HTTPS_PROXY`` and ``UV_INDEX_URL``; the proxy is what enforces the
    #: allow-list, so a runtime that ignores the variables still cannot reach
    #: anything except the proxy network.
    WORKSPACE_RUNTIME_PROXY_URL: str | None = None

    # Per-workspace disk quota, in MB. ENFORCED in two places: every write into
    # a workspace is refused if it would exceed this, and an execution is refused
    # once the workspace is already over it. Recorded and surfaced otherwise.
    #
    # What it is NOT: a filesystem quota. A single execution can overshoot before
    # the post-run measurement sees it, because plain Docker named volumes have no
    # quota support (``--storage-opt size`` needs overlay2-on-XFS with ``pquota``,
    # or devicemapper). The provider requests that flag when the daemon supports
    # it and records whether it took effect; see docs/cloud-workspaces.md for the
    # precise guarantee and the infrastructure that would make it hard.
    WORKSPACE_DISK_QUOTA_MB: int = 5120

    # Artifacts: files an execution leaves in this workspace-relative directory are
    # copied into object storage so they outlive the runtime that produced them.
    # Bounded on both axes because the directory is written by user code: an
    # unbounded copy would let one run fill the bucket.
    WORKSPACE_ARTIFACT_DIRECTORY: str = "outputs"
    WORKSPACE_MAX_ARTIFACTS: int = 20
    WORKSPACE_MAX_ARTIFACT_BYTES: int = 25 * 1024 * 1024
    WORKSPACE_RUNTIME_STOP_GRACE_SECONDS: int = 30
    # Seconds a container-side execution may run before the runtime kills it. The
    # ceiling a client may request is validated against this by the API schema.
    WORKSPACE_EXECUTION_TIMEOUT_SECONDS: int = 300
    # Bytes captured from each of stdout/stderr. Bounded at the provider so a
    # runaway ``print`` loop cannot exhaust the host's memory.
    WORKSPACE_MAX_OUTPUT_BYTES: int = 1_048_576
    # Guards rather than targets: they exist so one account cannot occupy the
    # execution host indefinitely.
    WORKSPACE_MAX_PER_USER: int = 20
    WORKSPACE_MAX_ACTIVE_EXECUTIONS: int = 5
    WORKSPACE_SNAPSHOT_RETENTION: int = 5

    # ------------------------------------------------------------------
    # Developer observability (API Logs + MCP Activity)
    # ------------------------------------------------------------------
    # Master switch for capturing API request events. Turning it off stops new
    # rows being written (the ingestion sink becomes a no-op) without removing
    # the endpoints, so the feature can be disabled in an emergency without a
    # rollback. Existing history stays readable.
    TELEMETRY_ENABLED: bool = True

    # How long request events and MCP tool invocations are kept. Bounded on
    # purpose: an observability table that grows forever is a cost and a privacy
    # liability, and "we keep it indefinitely" is not something the product
    # promises. Deleted by the cleanup worker on its normal interval.
    TELEMETRY_RETENTION_DAYS: int = 30

    # Ingestion batching. The queue is the backpressure boundary: past
    # `TELEMETRY_INGEST_MAX_QUEUE` items the writer drops rather than slowing a
    # request, and the drop is counted and logged.
    TELEMETRY_INGEST_BATCH_SIZE: int = 100
    TELEMETRY_INGEST_MAX_QUEUE: int = 10_000
    TELEMETRY_INGEST_FLUSH_SECONDS: float = 2.0

    # The longest window a single metrics/log query may cover. A request for
    # "all time" would scan the whole table; this bounds the work per call.
    TELEMETRY_MAX_RANGE_DAYS: int = 30

    # Live mode: how often a connected SSE client is sent a fresh aggregate, and
    # how many concurrent streams one process will hold. The cap is what keeps
    # "live dashboard" from becoming an unbounded resource: each stream costs one
    # small query per interval, so the ceiling is streams × interval.
    TELEMETRY_SSE_INTERVAL_SECONDS: float = 5.0
    TELEMETRY_SSE_MAX_CONNECTIONS: int = 25

    # Window used for the "current rate" reading, and the page size ceiling for
    # the log explorer. Both are server-side bounds: the client cannot ask for a
    # bigger page or a shorter rate window than these allow.
    TELEMETRY_CURRENT_WINDOW_SECONDS: int = 60
    TELEMETRY_MAX_PAGE_SIZE: int = 200
    TELEMETRY_DEFAULT_PAGE_SIZE: int = 50

    # Credit calculation — time-based, derived from worker compute seconds
    # Formula: credits_used = ceil(compute_seconds * CREDIT_BASE_RATE_PER_SECOND * format_multiplier)
    CREDIT_BASE_RATE_PER_SECOND: float = 0.5  # 0.5 credits per second of raw compute

    # Format complexity multipliers (higher = more expensive per second of compute)
    CREDIT_MULTIPLIER_DOCUMENT: float = 1.0   # PDF/DOCX — baseline
    CREDIT_MULTIPLIER_AUDIO: float = 1.2       # ffmpeg transcoding
    CREDIT_MULTIPLIER_VIDEO: float = 2.0       # ffmpeg video — heavy
    CREDIT_MULTIPLIER_IMAGE: float = 0.8       # lightweight Pillow ops
    CREDIT_MULTIPLIER_EBOOK: float = 1.5       # calibre conversions
    CREDIT_MULTIPLIER_ARCHIVE: float = 0.6     # simple re-packaging

    # Tier discount factors (multiply credits_used by this)
    CREDIT_DISCOUNT_GUEST: float = 1.0    # no discount
    CREDIT_DISCOUNT_FREE: float = 1.0     # no discount
    CREDIT_DISCOUNT_PRO: float = 0.8      # 20% off
    CREDIT_DISCOUNT_PRO_PLUS: float = 0.6  # 40% off
    CREDIT_DISCOUNT_ENTERPRISE: float = 0.5  # 50% off

    # ``extra="ignore"`` is deliberate during the cutover: deployments still
    # carry the retired auth/email/SMS variables, and a stale variable must not
    # prevent the API from booting after the owning service moved them.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Secrets that must never be used outside local development.
    _INSECURE_SECRETS = {
        "change-me-to-a-random-secret-key",
        "secret",
        "changeme",
        "your-secret-key",
    }

    _SUPPORTED_EMAIL_BACKENDS = frozenset({"auto", "console", "smtp", "resend"})

    # Algorithms `jwt_provider` may be configured with.
    #
    # Symmetric only: it signs AND verifies with the same `SECRET_KEY`, so an
    # asymmetric algorithm could never round-trip. The value that actually
    # matters here is `none` — pyjwt accepts it, which would make every token
    # this service hands out trivially forgeable — so the setting is checked at
    # boot rather than trusted.
    _SUPPORTED_ALGORITHMS = frozenset({"HS256", "HS384", "HS512"})

    _SUPPORTED_SMS_BACKENDS = frozenset({"auto", "console", "twilio"})

    _SUPPORTED_AI_BACKENDS = frozenset({"auto", "openai", "gemini", "echo"})

    #: Runtime providers this deployment can construct. ``docker`` is the only
    #: adapter implemented; a managed sandbox would be added here and in
    #: ``adapters/runtime/factory.py``.
    _SUPPORTED_RUNTIME_PROVIDERS = frozenset({"docker"})

    #: Outbound-network policies the provider adapter can actually build. Each
    #: maps to a concrete container network topology — see the settings block.
    _SUPPORTED_EGRESS_POLICIES = frozenset({"none", "proxy", "unrestricted"})

    def _resolve_email_backend(self) -> str:
        """The concrete email transport to use: console | smtp | resend.

        ``auto`` prefers a real transport over a discard transport, checking
        Resend first (an API key is a deliberate, single-purpose credential)
        before SMTP. Callers should use this rather than reading
        ``EMAIL_BACKEND`` directly so the resolution rule lives in one place.
        """
        configured = self.EMAIL_BACKEND.strip().lower()
        if configured != "auto":
            return configured
        if self.RESEND_API_KEY and self.RESEND_API_KEY.get_secret_value().strip():
            return "resend"
        if self.SMTP_HOST:
            return "smtp"
        return "console"

    def _resolve_sms_backend(self) -> str:
        """The concrete SMS transport to use: console | twilio.

        ``auto`` resolves to Twilio only when *all* of the account SID, auth
        token and from-number are set — a partial configuration would produce a
        transport that fails on every send, which is strictly worse than the
        console sink that at least reports the code. Callers should use this
        rather than reading ``SMS_BACKEND`` directly so the rule lives in one
        place.
        """
        configured = self.SMS_BACKEND.strip().lower()
        if configured != "auto":
            return configured
        if (
            self.TWILIO_ACCOUNT_SID is not None
            and self.TWILIO_AUTH_TOKEN is not None
            and self.TWILIO_FROM_NUMBER
        ):
            return "twilio"
        return "console"

    def _ai_key_present(self) -> bool:
        """True when a usable AI API key is configured.

        A blank value does not count. ``.env.example`` ships ``AI_API_KEY=``
        (empty), and treating that as "configured" would make a copied template
        resolve to the real provider and then fail every turn with a 401 — the
        exact opposite of the ``auto`` promise that an unconfigured deployment
        still works. (``EMAIL_BACKEND`` has the same trap; this one is closed.)
        """
        if self.AI_API_KEY is None:
            return False
        return bool(self.AI_API_KEY.get_secret_value().strip())

    def _resolve_ai_backend(self) -> str:
        """The concrete assistant backend to use: openai | gemini | echo.

        ``auto`` prefers a real model over the local rule engine: an API key is
        a deliberate, single-purpose credential, so its presence is the signal
        that the operator wants real completions. ``auto`` can only resolve to
        the *generic* OpenAI-compatible transport — it cannot guess which vendor
        a bare key belongs to — so naming Gemini is an explicit choice
        (``AI_BACKEND=gemini``). Callers should use this rather than reading
        ``AI_BACKEND`` directly so the rule lives in one place (the API lifespan
        and the ``/status`` endpoint both rely on it).
        """
        configured = self.AI_BACKEND.strip().lower()
        if configured != "auto":
            return configured
        if self._ai_key_present():
            return "openai"
        return "echo"

    def ai_base_url(self) -> str:
        """The completion endpoint for the resolved backend.

        The base URL is provider-aware so ``AI_BACKEND=gemini`` is a complete
        switch on its own: it defaults to Google's OpenAI-compatibility endpoint
        instead of inheriting ``AI_BASE_URL`` (whose default is OpenAI's), which
        would send a Gemini key to api.openai.com.
        """
        if self._resolve_ai_backend() == "gemini":
            return self.AI_GEMINI_BASE_URL
        return self.AI_BASE_URL

    # ------------------------------------------------------------------
    # MCP (AI agent access)
    # ------------------------------------------------------------------

    def mcp_resource_url(self) -> str:
        """Public URL of the MCP endpoint (the RFC 8707 resource indicator).

        Doubles as the OAuth **issuer** identifier: this service is its own
        authorization server, and the SDK serves the AS metadata at
        ``{issuer}/.well-known/oauth-authorization-server`` — which is exactly
        where a client that discovered us through the protected-resource
        metadata will look.
        """
        configured = (self.MCP_RESOURCE_URL or "").strip()
        if configured:
            return configured.rstrip("/")
        # Development default: the API's own local port (NOT the SPA origin —
        # the MCP endpoint lives on the API).
        return "http://localhost:8000/mcp"

    def mcp_issuer_url(self) -> str:
        """OAuth issuer identifier: the external identity service."""
        return self.IDENTITY_ISSUER.rstrip("/")

    def mcp_consent_url(self) -> str:
        """Absolute identity consent URL for the browser authorization flow."""
        return f"{self.IDENTITY_ISSUER.rstrip('/')}/consent"

    def _validate_mcp(self, environment: str) -> None:
        """Check the MCP configuration, hard-failing only on unsafe choices.

        Two tiers on purpose, because the two situations have different
        consequences:

        * A **deliberately configured** non-HTTPS ``MCP_RESOURCE_URL`` in
          production is a boot failure. That value is the token audience, and
          the audience is what makes a token usable only at this server — so an
          http URL that can be rewritten in transit is a security problem, not
          a broken deployment.
        * An **unset** ``MCP_RESOURCE_URL`` in production only logs a warning.
          The audience then defaults to a loopback URL, so no remote client can
          obtain a usable token — fail-safe, just non-functional. Aborting a
          boot over it would take the whole API down for a feature the operator
          may simply not want yet, which is the worse outcome.

        Ordering matters too: ``validate_settings`` calls this **last**, so it
        can never mask the more specific SECRET_KEY / ALLOWED_ORIGINS /
        BACKBLAZE_USE_SSL failures that are the actually actionable ones.
        """
        if not self.MCP_ENABLED:
            return
        for label, value in (
            ("MCP_ACCESS_TOKEN_TTL_MINUTES", self.MCP_ACCESS_TOKEN_TTL_MINUTES),
            ("MCP_REFRESH_TOKEN_TTL_DAYS", self.MCP_REFRESH_TOKEN_TTL_DAYS),
            ("MCP_AUTHORIZATION_CODE_TTL_MINUTES", self.MCP_AUTHORIZATION_CODE_TTL_MINUTES),
            ("MCP_ATTACHMENT_MAX_BYTES", self.MCP_ATTACHMENT_MAX_BYTES),
            ("MCP_UPLOAD_LINK_TTL_SECONDS", self.MCP_UPLOAD_LINK_TTL_SECONDS),
            ("MCP_UPLOAD_RATE_LIMIT", self.MCP_UPLOAD_RATE_LIMIT),
        ):
            if value <= 0:
                raise RuntimeError(f"{label} must be positive.")
        if self.MCP_ATTACHMENT_MAX_BYTES < 1024:
            # A cap below 1 KiB would refuse every real file; a typo that made it
            # 0 is already caught above, but this makes the intent explicit.
            raise RuntimeError("MCP_ATTACHMENT_MAX_BYTES must be at least 1024 bytes.")
        if not self.MCP_CONSENT_PATH.startswith("/"):
            raise RuntimeError("MCP_CONSENT_PATH must be an absolute SPA path (e.g. /app/authorize).")
        resource = self.mcp_resource_url()
        configured = bool((self.MCP_RESOURCE_URL or "").strip())
        if environment == "production":
            if not resource.startswith("https://"):
                if configured:
                    # The operator deliberately set a plaintext audience. That
                    # is not a broken deployment, it is an unsafe one: the
                    # audience is what makes a token usable only here, and an
                    # http URL can be rewritten in transit. Refuse to boot.
                    raise RuntimeError(
                        "MCP_RESOURCE_URL must be an absolute https:// URL in production "
                        f"(got {resource!r}). It is the token audience and the OAuth issuer, "
                        "so a plaintext value would let an attacker forge a token for this "
                        "server. Set it to the public API origin, e.g. "
                        "https://transform-api-7b3g.onrender.com/mcp."
                    )
                # Left at the development default. This is not a vulnerability —
                # the audience is a loopback URL, so only a localhost client can
                # obtain a usable token — but it does mean no real AI client can
                # connect, and the failure will look like "the app is broken"
                # rather than "a setting is missing". Say so at WARNING (which
                # survives the production log level) instead of aborting a boot
                # over a feature that may simply not be wanted yet.
                logger.warning(
                    "MCP_RESOURCE_URL is not set, so the MCP endpoint advertises %r as its "
                    "audience and OAuth issuer. Remote AI clients will not be able to "
                    "connect. Set it to the public API origin (e.g. "
                    "https://transform-api-7b3g.onrender.com/mcp), or set MCP_ENABLED=false "
                    "to remove the endpoint.",
                    resource,
                )
            elif not resource.endswith("/mcp"):
                logger.warning(
                    "MCP_RESOURCE_URL (%s) does not end in /mcp; the MCP endpoint is "
                    "mounted at /mcp, so tokens minted with a different audience will "
                    "be rejected as soon as validate_token_resource is enforced.",
                    resource,
                )

    def ai_model_for_level(self, level: str) -> str:
        """The model id to call for an assistant ``level``.

        The level vocabulary (``standard`` / ``advanced`` / ``priority``) is a
        domain concept (see ``assistant_policy``); the model id is deployment
        configuration. This is the one place the two meet.

        A blank per-level setting — and any level this build does not know —
        falls back to ``AI_MODEL``. That fallback is the whole reason the
        feature is backwards compatible: an existing single-model deployment
        that sets only ``AI_MODEL`` serves that model to every plan, exactly as
        it did before per-level models existed.
        """
        by_level = {
            "standard": self.AI_MODEL_STANDARD,
            "advanced": self.AI_MODEL_ADVANCED,
            "priority": self.AI_MODEL_PRIORITY,
        }
        return by_level.get(level.strip().lower(), "").strip() or self.AI_MODEL

    def _twilio_credentials_complete(self) -> bool:
        """True when every Twilio credential is present."""
        return (
            self.TWILIO_ACCOUNT_SID is not None
            and self.TWILIO_AUTH_TOKEN is not None
            and bool(self.TWILIO_FROM_NUMBER)
        )

    def _validate_upload_limits(self) -> None:
        """Guard the upload-size and multipart invariants.

        These are checked for EVERY environment, not just production: a
        nonsensical limit (a zero-byte cap, a part size that only fails at the
        end of a multi-gigabyte transfer) is a functional bug locally too, and
        it is much cheaper to fail at boot than to explain a mid-upload 400.
        """
        if self.MAX_UPLOAD_FILE_SIZE_BYTES <= 0:
            raise RuntimeError(
                "MAX_UPLOAD_FILE_SIZE_BYTES must be positive — a zero ceiling "
                "rejects every upload."
            )

        # The ceiling is the one number a tier may not exceed, otherwise the
        # API would advertise a per-file cap the object store cannot accept.
        tier_caps = {
            "GUEST_MAX_FILE_SIZE": self.GUEST_MAX_FILE_SIZE,
            "FREE_MAX_FILE_SIZE": self.FREE_MAX_FILE_SIZE,
            "PRO_MAX_FILE_SIZE": self.PRO_MAX_FILE_SIZE,
            "PRO_PLUS_MAX_FILE_SIZE": self.PRO_PLUS_MAX_FILE_SIZE,
            "ENTERPRISE_MAX_FILE_SIZE": self.ENTERPRISE_MAX_FILE_SIZE,
        }
        for name, value in tier_caps.items():
            if value <= 0:
                raise RuntimeError(f"{name} must be positive.")
            if value > self.MAX_UPLOAD_FILE_SIZE_BYTES:
                raise RuntimeError(
                    f"{name} ({value}) must not exceed "
                    f"MAX_UPLOAD_FILE_SIZE_BYTES "
                    f"({self.MAX_UPLOAD_FILE_SIZE_BYTES}) — a tier cannot accept "
                    "a file larger than the store's single-file ceiling."
                )

        if self.MULTIPART_PART_SIZE_BYTES <= 0:
            raise RuntimeError("MULTIPART_PART_SIZE_BYTES must be positive.")
        if self.MULTIPART_THRESHOLD_BYTES <= 0:
            raise RuntimeError("MULTIPART_THRESHOLD_BYTES must be positive.")
        if self.MULTIPART_THRESHOLD_BYTES > self.MAX_UPLOAD_FILE_SIZE_BYTES:
            # Otherwise a file between the ceiling and the threshold would be
            # neither accepted whole nor routed to multipart: a dead zone.
            raise RuntimeError(
                "MULTIPART_THRESHOLD_BYTES must not exceed "
                "MAX_UPLOAD_FILE_SIZE_BYTES; a file above the threshold must "
                "still be uploadable."
            )

        # S3 accepts at most 10 000 parts. ``ceil(ceiling / part_size)`` is the
        # number of parts the LARGEST legal upload needs; if that exceeds the
        # limit, a maximal upload would be rejected by the provider only after
        # the transfer completed. Arithmetic for the defaults:
        #   ceil(5 GiB / 64 MiB) = ceil(5368709120 / 67108864) = 80 parts.
        parts_for_ceiling = -(-self.MAX_UPLOAD_FILE_SIZE_BYTES // self.MULTIPART_PART_SIZE_BYTES)
        if parts_for_ceiling > _S3_MAX_MULTIPART_PARTS:
            required = -(-self.MAX_UPLOAD_FILE_SIZE_BYTES // _S3_MAX_MULTIPART_PARTS)
            raise RuntimeError(
                f"MULTIPART_PART_SIZE_BYTES ({self.MULTIPART_PART_SIZE_BYTES}) is "
                f"too small: the {self.MAX_UPLOAD_FILE_SIZE_BYTES}-byte ceiling "
                f"would need {parts_for_ceiling} parts, over the "
                f"{_S3_MAX_MULTIPART_PARTS}-part S3 limit. Use at least "
                f"{required} bytes."
            )

        if self.UPLOAD_URL_TTL_MINUTES <= 0:
            raise RuntimeError("UPLOAD_URL_TTL_MINUTES must be positive.")
        if self.LARGE_UPLOAD_URL_TTL_MINUTES <= 0:
            raise RuntimeError(
                "LARGE_UPLOAD_URL_TTL_MINUTES must be positive — a non-positive "
                "window issues multipart URLs that are dead on arrival."
            )

    def identity_mcp_audience(self) -> str:
        """The single audience accepted for MCP bearer tokens."""
        configured = (self.IDENTITY_MCP_AUDIENCE or "").strip()
        return configured or self.mcp_resource_url()

    def _validate_identity(self, environment: str) -> None:
        """Guard the identity client configuration."""
        if not self.IDENTITY_ISSUER.strip():
            raise RuntimeError("IDENTITY_ISSUER must not be blank.")
        client_id = (self.IDENTITY_INTROSPECTION_CLIENT_ID or "").strip()
        client_secret = (
            self.IDENTITY_INTROSPECTION_CLIENT_SECRET.get_secret_value().strip()
            if self.IDENTITY_INTROSPECTION_CLIENT_SECRET is not None
            else ""
        )
        if bool(client_id) != bool(client_secret):
            raise RuntimeError(
                "IDENTITY_INTROSPECTION_CLIENT_ID and "
                "IDENTITY_INTROSPECTION_CLIENT_SECRET must be set together."
            )
        if not self.INTERNAL_TOKEN or not self.INTERNAL_TOKEN.get_secret_value().strip():
            logger.warning(
                "INTERNAL_TOKEN is not set; internal endpoints (account purge) "
                "will refuse requests until it is configured."
            )
        if environment == "production" and not self.GATEWAY_SHARED_SECRET:
            logger.warning(
                "GATEWAY_SHARED_SECRET is not set; gateway-attested API-key "
                "headers will be ignored and only bearer JWTs will authenticate."
            )
        if self.LEGACY_HS256_SECRET is not None:
            if environment == "production" and not (self.LEGACY_HS256_EXPIRES_AT or "").strip():
                raise RuntimeError(
                    "LEGACY_HS256_SECRET requires LEGACY_HS256_EXPIRES_AT in "
                    "production, so the symmetric-token compatibility window "
                    "cannot become permanent."
                )
            logger.warning(
                "LEGACY_HS256_SECRET is set: legacy HS256 access tokens are "
                "accepted until %s.",
                self.LEGACY_HS256_EXPIRES_AT or "the process restarts",
            )

    def validate_settings(self) -> None:
        self._validate_identity(self.ENVIRONMENT)
        """Fail fast at startup when the configuration is unsafe for production.

        Named ``validate_settings`` and NOT ``validate``: ``BaseSettings`` has a
        (deprecated) ``validate`` classmethod, so a same-named instance method
        silently shadows a pydantic API.
        """
        environment = self.ENVIRONMENT.strip().lower()

        # Workspace runtime provider. An unknown value is rejected rather than
        # falling back to Docker: a deployment that asked for a different
        # isolation model must not silently receive containers instead.
        provider = self.WORKSPACE_RUNTIME_PROVIDER.strip().lower()
        if provider not in self._SUPPORTED_RUNTIME_PROVIDERS:
            raise RuntimeError(
                f"Unsupported WORKSPACE_RUNTIME_PROVIDER "
                f"{self.WORKSPACE_RUNTIME_PROVIDER!r}; expected one of "
                f"{sorted(self._SUPPORTED_RUNTIME_PROVIDERS)}."
            )
        for name in (
            "WORKSPACE_EXECUTION_TIMEOUT_SECONDS",
            "WORKSPACE_MAX_OUTPUT_BYTES",
            "WORKSPACE_MAX_PER_USER",
            "WORKSPACE_MAX_ACTIVE_EXECUTIONS",
            "WORKSPACE_SNAPSHOT_RETENTION",
            "WORKSPACE_DISK_QUOTA_MB",
        ):
            if getattr(self, name) <= 0:
                raise RuntimeError(f"{name} must be positive.")

        # Egress policy. An unknown value is rejected rather than falling back,
        # because "we asked for an isolated runtime and quietly got an
        # unrestricted one" is the single worst way this setting could fail.
        egress = self.WORKSPACE_RUNTIME_EGRESS.strip().lower()
        if egress not in self._SUPPORTED_EGRESS_POLICIES:
            raise RuntimeError(
                f"Unsupported WORKSPACE_RUNTIME_EGRESS {self.WORKSPACE_RUNTIME_EGRESS!r}; "
                f"expected one of {sorted(self._SUPPORTED_EGRESS_POLICIES)}."
            )
        if egress == "proxy":
            # Both are load-bearing: without the network the runtime would land
            # on the default bridge (unrestricted), and without the URL nothing
            # would use the proxy. Failing the boot is better than starting a
            # proxy-policy deployment that is silently unrestricted.
            if not self.WORKSPACE_RUNTIME_PROXY_NETWORK:
                raise RuntimeError(
                    "WORKSPACE_RUNTIME_EGRESS=proxy requires "
                    "WORKSPACE_RUNTIME_PROXY_NETWORK."
                )
            if not self.WORKSPACE_RUNTIME_PROXY_URL:
                raise RuntimeError(
                    "WORKSPACE_RUNTIME_EGRESS=proxy requires "
                    "WORKSPACE_RUNTIME_PROXY_URL."
                )
        elif egress == "unrestricted":
            logger.warning(
                "WORKSPACE_RUNTIME_EGRESS=unrestricted: executed code can reach any "
                "routable address, including cloud metadata endpoints. This is not "
                "safe for untrusted code; use 'none' or 'proxy'."
            )

        # Email transport. An explicit choice is honoured or rejected — never
        # silently downgraded to the console sink, because that would drop real
        # verification emails for real users while every health check stayed
        # green. ``auto`` is exempt: it exists precisely to fall back.
        email_backend = self.EMAIL_BACKEND.strip().lower()
        if email_backend not in self._SUPPORTED_EMAIL_BACKENDS:
            raise RuntimeError(
                f"Unsupported EMAIL_BACKEND {self.EMAIL_BACKEND!r}; expected one of "
                f"{sorted(self._SUPPORTED_EMAIL_BACKENDS)}."
            )
        if (
            email_backend == "resend"
            and (
                self.RESEND_API_KEY is None
                or not self.RESEND_API_KEY.get_secret_value().strip()
            )
        ):
            raise RuntimeError("EMAIL_BACKEND=resend requires RESEND_API_KEY.")
        if email_backend == "smtp" and not self.SMTP_HOST:
            raise RuntimeError("EMAIL_BACKEND=smtp requires SMTP_HOST.")
        if self.SMTP_USE_SSL and self.SMTP_USE_STARTTLS:
            # Both at once means "connect with TLS, then upgrade to TLS".
            raise RuntimeError(
                "SMTP_USE_SSL and SMTP_USE_STARTTLS are mutually exclusive; "
                "use SMTP_USE_SSL for port 465 or SMTP_USE_STARTTLS for port 587."
            )
        if self.EMAIL_VERIFICATION_TTL_HOURS <= 0:
            raise RuntimeError("EMAIL_VERIFICATION_TTL_HOURS must be positive.")
        if self.PASSWORD_RESET_TTL_MINUTES <= 0:
            # Fail closed at boot: a non-positive TTL issues reset links that are
            # already dead, which reads as "reset is broken" to every user while
            # every health check stays green.
            raise RuntimeError("PASSWORD_RESET_TTL_MINUTES must be positive.")

        # SMS transport. Same contract as email: an explicit choice is honoured
        # or rejected, never silently downgraded to the console sink. A
        # deployment that thinks it is texting users must not be writing codes
        # to a log instead.
        sms_backend = self.SMS_BACKEND.strip().lower()
        if sms_backend not in self._SUPPORTED_SMS_BACKENDS:
            raise ValueError(
                f"Unsupported SMS_BACKEND {self.SMS_BACKEND!r}; expected one of "
                f"{sorted(self._SUPPORTED_SMS_BACKENDS)}."
            )
        if sms_backend == "twilio" and not self._twilio_credentials_complete():
            raise RuntimeError(
                "SMS_BACKEND=twilio requires TWILIO_ACCOUNT_SID, "
                "TWILIO_AUTH_TOKEN and TWILIO_FROM_NUMBER."
            )
        if self.PHONE_VERIFICATION_TTL_MINUTES <= 0:
            raise RuntimeError("PHONE_VERIFICATION_TTL_MINUTES must be positive.")
        if self.PHONE_VERIFICATION_MAX_ATTEMPTS <= 0:
            raise RuntimeError(
                "PHONE_VERIFICATION_MAX_ATTEMPTS must be positive — a code with "
                "no attempt ceiling is brute-forceable in seconds."
            )

        # Checkout presentation. An unknown value is rejected rather than
        # ignored: silently falling back to ``auto`` would leave an operator
        # who typed ``embeded`` believing the kill switch was armed.
        checkout_ui_mode = self.STRIPE_CHECKOUT_UI_MODE.strip().lower()
        if checkout_ui_mode not in _SUPPORTED_CHECKOUT_UI_MODES:
            raise ValueError(
                f"Unsupported STRIPE_CHECKOUT_UI_MODE {self.STRIPE_CHECKOUT_UI_MODE!r}; "
                f"expected one of {sorted(_SUPPORTED_CHECKOUT_UI_MODES)}."
            )

        # Payment grace period. Every one of these is load-bearing for the
        # "at most three business days" guarantee, and a bad value here fails
        # open (longer paid access), so each is rejected at boot rather than
        # defaulted.
        if self.PAYMENT_GRACE_BUSINESS_DAYS < 0:
            raise RuntimeError("PAYMENT_GRACE_BUSINESS_DAYS cannot be negative.")
        if self.PAYMENT_GRACE_SWEEP_INTERVAL_SECONDS <= 0:
            raise RuntimeError("PAYMENT_GRACE_SWEEP_INTERVAL_SECONDS must be positive.")
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(self.PAYMENT_GRACE_TIMEZONE)
        except Exception as exc:  # ZoneInfoNotFoundError / ValueError
            raise RuntimeError(
                f"Unsupported PAYMENT_GRACE_TIMEZONE {self.PAYMENT_GRACE_TIMEZONE!r}: "
                f"{exc}"
            ) from exc
        try:
            from src.domain.subscriptions.policies.payment_grace import parse_holidays

            parse_holidays(self.PAYMENT_GRACE_HOLIDAYS)
        except ValueError as exc:
            raise RuntimeError(
                "PAYMENT_GRACE_HOLIDAYS must be a comma-separated list of ISO dates "
                f"(e.g. 2026-12-25); got {self.PAYMENT_GRACE_HOLIDAYS!r}: {exc}"
            ) from exc
        # A configured Stripe key with no webhook secret is a silent-money-loss
        # configuration: checkout succeeds and the customer is charged, but
        # every event answers 501, so the tier is never granted. Fail at boot.
        if self.STRIPE_SECRET_KEY and not self.STRIPE_WEBHOOK_SECRET:
            raise RuntimeError(
                "STRIPE_SECRET_KEY is configured but STRIPE_WEBHOOK_SECRET is not. "
                "Checkout would charge customers while every webhook is rejected, "
                "so no subscription would ever activate."
            )

        # AI assistant. Same contract as email/SMS: an explicit choice is
        # honoured or rejected, never silently downgraded. ``auto`` is exempt
        # (it exists to resolve), and ``echo`` is always accepted — it is a
        # working backend, not a broken one.
        ai_backend = self.AI_BACKEND.strip().lower()
        if ai_backend not in self._SUPPORTED_AI_BACKENDS:
            raise ValueError(
                f"Unsupported AI_BACKEND {self.AI_BACKEND!r}; expected one of "
                f"{sorted(self._SUPPORTED_AI_BACKENDS)}."
            )
        if ai_backend in ("openai", "gemini") and not self._ai_key_present():
            raise RuntimeError(f"AI_BACKEND={ai_backend} requires AI_API_KEY.")
        # Validate the URL the resolved backend will actually call. For
        # ``gemini`` that is AI_GEMINI_BASE_URL, not AI_BASE_URL — checking the
        # wrong one would pass a broken Gemini URL and fail on the first turn.
        base_url = self.ai_base_url()
        base_url_setting = "AI_GEMINI_BASE_URL" if ai_backend == "gemini" else "AI_BASE_URL"
        if not base_url.startswith(("http://", "https://")):
            # Without this, a typo (``api.openai.com/v1`` with no scheme) turns
            # every assistant turn into an opaque transport error at runtime
            # instead of a one-line startup failure.
            raise RuntimeError(
                f"{base_url_setting} {base_url!r} must start with http:// or "
                "https://."
            )
        if self.AI_MAX_TOOL_ITERATIONS < 1:
            # Zero iterations means the model is never called, so every turn
            # ends in the "ran out of steps" fallback. That is a configuration
            # bug, not a feature.
            raise RuntimeError(
                "AI_MAX_TOOL_ITERATIONS must be >= 1 so the assistant can "
                "produce at least one completion per turn."
            )

        self._validate_upload_limits()

        # Environment-independent: a forgeable signing algorithm is a hazard in
        # development too (dev tokens are real tokens, and the same process
        # configuration is what a deployment copies).
        if self.ALGORITHM not in self._SUPPORTED_ALGORITHMS:
            raise RuntimeError(
                f"Unsupported ALGORITHM {self.ALGORITHM!r}; expected one of "
                f"{sorted(self._SUPPORTED_ALGORITHMS)}."
            )

        if self.MAX_REQUEST_BODY_BYTES < 1024:
            # A cap below 1 KiB would reject legitimate requests; a typo that
            # made it 0 would reject everything. Fail loudly at boot.
            raise RuntimeError("MAX_REQUEST_BODY_BYTES must be at least 1024 bytes.")

        if self.MCP_MAX_REQUEST_BODY_BYTES < 1024:
            raise RuntimeError("MCP_MAX_REQUEST_BODY_BYTES must be at least 1024 bytes.")

        if environment not in _SUPPORTED_ENVIRONMENTS:
            # Fail closed: an unrecognised value (e.g. "prod") must not silently
            # skip the production checks below.
            raise RuntimeError(
                f"Unsupported ENVIRONMENT {self.ENVIRONMENT!r}; expected one of "
                f"{sorted(_SUPPORTED_ENVIRONMENTS)}."
            )
        if environment == "production":
            secret = self.SECRET_KEY.get_secret_value()
            if secret in self._INSECURE_SECRETS or len(secret) < 32:
                raise RuntimeError(
                    "SECRET_KEY must be a strong random secret (>=32 chars) in production."
                )
            if "*" in self.ALLOWED_ORIGINS:
                raise RuntimeError(
                    "ALLOWED_ORIGINS must not contain '*' when credentials are allowed "
                    "(CORS + credentials requires explicit origins) in production."
                )
            if self.BACKBLAZE_USE_SSL is False:
                raise RuntimeError(
                    "BACKBLAZE_USE_SSL must be true for object storage in production."
                )
            if self.ENCRYPTION_MASTER_KEY is None:
                # ISO 27001 A.8.24 / A.8.25: at-rest encryption is a production
                # requirement. Refuse to start with plaintext object storage.
                raise RuntimeError(
                    "ENCRYPTION_MASTER_KEY must be configured in production to "
                    "encrypt files at rest."
                )

        self._warn_on_degraded_email_delivery()
        self._warn_on_degraded_sms_delivery()
        # Deliberately LAST: it is the least specific check (an MCP misconfiguration
        # is never the reason a boot should fail for a deployment that does not
        # want MCP), and running it first masked the SECRET_KEY / ALLOWED_ORIGINS /
        # BACKBLAZE_USE_SSL errors that are the actually actionable ones.
        self._validate_mcp(environment)

    def _warn_on_degraded_sms_delivery(self) -> None:
        """Log when phone-verification codes cannot actually be delivered.

        A WARNING, not a startup failure — same reasoning as the email check.
        The consequence is bounded and self-healing: the console transport
        reports the code in the API log, so the flow still completes for a
        developer or for an operator who is watching, and the endpoint keeps
        answering honestly (202 with a log line, not a silent success). Real
        delivery switches on by itself as soon as the Twilio credentials are
        added.

        The one case that must never pass quietly is a *partial* Twilio
        configuration under ``auto``: the operator clearly intended to send real
        SMS (they added some credentials) but the transport silently fell back
        to console. That is called out explicitly, because there is no gate to
        fail open here — nothing else would surface it.
        """
        if self._resolve_sms_backend() != "console":
            return

        if (
            self.TWILIO_ACCOUNT_SID is not None
            or self.TWILIO_AUTH_TOKEN is not None
            or self.TWILIO_FROM_NUMBER
        ):
            logger.warning(
                "SMS_BACKEND=%s resolved to the console transport, but Twilio "
                "credentials are partially configured. Phone-verification codes "
                "will be written to the log, NOT sent. Set "
                "TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_FROM_NUMBER "
                "(all three), or SMS_BACKEND=console to make this intentional.",
                self.SMS_BACKEND,
            )
            return

        logger.warning(
            "SMS delivery is not configured (SMS_BACKEND=%s); "
            "phone-verification codes will be written to the log, not sent.",
            self.SMS_BACKEND,
        )

    def _warn_on_degraded_email_delivery(self) -> None:
        """Log loudly when verification email cannot actually be delivered.

        Deliberately a WARNING rather than a startup failure. A hard failure
        here would turn "credentials not added yet" into a total API outage
        (``RUN_MIGRATIONS``-style startup abort), which is a far worse outcome
        than a degraded feature — and the fix is an env var, which the operator
        may not be able to set at the moment the deploy lands.

        The consequence of the degraded mode is bounded and self-healing:
        ``register_user`` suspends the verification gate while no real transport
        is configured, so registration and sign-in keep working exactly as they
        did before this feature existed, and full enforcement switches on by
        itself as soon as a transport is configured. Nothing is ever silently
        half-enforced.
        """
        if self._resolve_email_backend() != "console":
            if "localhost" in self.APP_BASE_URL or "127.0.0.1" in self.APP_BASE_URL:
                # Checked regardless of transport: a localhost link is broken
                # whether it is sent by Resend, SMTP, or nobody at all.
                logger.error(
                    "APP_BASE_URL is %r, so verification links would point at the "
                    "developer's machine and be unusable for real users. Set it to "
                    "the public SPA origin (e.g. https://transform-web.onrender.com).",
                    self.APP_BASE_URL,
                )
            return

        if self.EMAIL_VERIFICATION_REQUIRED:
            logger.error(
                "Email delivery is not configured (EMAIL_BACKEND=%s), so email "
                "verification is SUSPENDED: new accounts are still marked "
                "unverified and no verification email can be sent, but sign-in is "
                "NOT blocked, because blocking it would lock out every new signup "
                "with no way to recover. Set RESEND_API_KEY (or SMTP_HOST + SMTP_* "
                "/ EMAIL_BACKEND=smtp) to enable real delivery and enforcement.",
                self.EMAIL_BACKEND,
            )
        else:
            logger.warning(
                "Email delivery is not configured (EMAIL_BACKEND=%s); verification "
                "emails will be logged, not sent.",
                self.EMAIL_BACKEND,
            )

        if "localhost" in self.APP_BASE_URL or "127.0.0.1" in self.APP_BASE_URL:
            logger.error(
                "APP_BASE_URL is %r, so verification links would point at the "
                "developer's machine and be unusable for real users. Set it to the "
                "public SPA origin (e.g. https://transform-web.onrender.com).",
                self.APP_BASE_URL,
            )


@lru_cache
def get_settings() -> Settings:
    settings = Settings()  # type: ignore[call-arg]
    settings.validate_settings()
    return settings
