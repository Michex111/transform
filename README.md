# Transform - File Converter Backend

A production-ready file conversion SaaS platform built with FastAPI, featuring real-time progress tracking, subscription-based billing, secure file storage, and a distributed worker architecture.

## Architecture

```
┌─────────┐     ┌──────────┐     ┌────────────┐     ┌───────────────┐
│ Client  │────▶│  Nginx   │────▶│  FastAPI   │────▶│  PostgreSQL   │
│ (Web)   │     │  (Proxy) │     │  (API)     │     │  (Jobs/Users) │
└─────────┘     └──────────┘     └─────┬──────┘     └───────────────┘
                                       │
                                ┌──────▼──────┐     ┌───────────────┐
                                │    Redis    │◀────│   Workers     │
                                │  (Streams)  │     │  (Converter)  │
                                └──────┬──────┘     └───────┬───────┘
                                       │                    │
                                ┌──────▼──────┐     ┌───────▼───────┐
                                │     SSE     │     │  S3 / Minio   │
                                │  (Events)   │     │  (Storage)    │
                                └─────────────┘     └───────────────┘
```

### Service Topology

The API and the web UI are **separate deployables** that communicate
cross-origin:

| Service | What it is | Serves |
|---------|------------|--------|
| `transform-api` | FastAPI backend (Docker, `deployment/docker/worker.Dockerfile`) | `/api/*`, `/health`, `/ready`, `/metrics`, `/docs`, `/redoc`, `/openapi.json` |
| `transform-web` | React SPA (static site, `web/`) | the UI, with a client-side-routing fallback to `index.html` |

The API deliberately does **not** serve the SPA — `/` and any unknown path
return a JSON `404`, never an HTML application shell. Two consequences:

- The API must allow-list the SPA origin in `ALLOWED_ORIGINS` (CORS) and in
  `S3_CORS_ALLOWED_ORIGINS` (the browser uploads directly to object storage
  with a presigned `PUT`).
- The SPA learns the API origin at **build** time from `VITE_API_BASE_URL`
  (Vite inlines `VITE_*` variables, so it must be set when `npm run build` runs).

Locally the two run same-origin through the Vite dev-server proxy, so no CORS
setup is needed for development.

### Tech Stack
- **API Framework**: FastAPI (async Python)
- **Frontend**: React 18 + TypeScript + Vite SPA (`web/`), deployed as a separate static site
- **Database**: PostgreSQL 15 with SQLAlchemy 2.0 (async)
- **Queue/Events**: Redis Streams with consumer groups
- **Storage**: S3-compatible (Minio local, Backblaze B2/AWS S3 production)
- **Auth**: `transform-identity` (OIDC/OAuth 2.1) — the API verifies RS256 access
  tokens locally via JWKS and trusts gateway-attested API keys. It does not
  store users, passwords, or API keys.
- **Payments**: Stripe (subscriptions, credit purchases)
- **Workers**: Async Python workers with retry and backoff

## Features

### File Conversion
- **Documents**: PDF ↔ DOCX, DOCX ↔ HTML, PDF ↔ HTML, XLSX ↔ CSV
- **Audio**: MP3 ↔ WAV, WAV ↔ FLAC, MP3 ↔ OGG, MP3 ↔ M4A
- **Video**: MP4 ↔ AVI, MP4 ↔ MOV, AVI ↔ MKV, Video → GIF
- **Images**: JPEG ↔ PNG, PNG ↔ WEBP, SVG → PNG
- **PDF to image**: PDF → PNG, JPG, JPEG, WEBP, BMP (one image per page; a
  multi-page PDF is bundled into a ZIP), PDF → TIFF and PDF → GIF (all pages in
  the single multi-page file)
- **Image to PDF**: JPG, JPEG, PNG, WEBP, GIF, BMP, TIFF, ICO and AVIF → PDF,
  plus SVG → PDF (rendered as vectors, not rasterised). Each page keeps the
  image's pixel size, scaled by the file's own DPI when it has one (otherwise
  1 pixel = 1 point); an animated GIF or multi-page TIFF becomes one PDF page
  per frame.
- **Ebooks**: EPUB ↔ PDF, EPUB ↔ MOBI, EPUB → TXT
- **Archives**: ZIP ↔ TAR

### User Management
- Guest access (rate-limited, 50MB limit)
- Free tier (5GB storage, 50 conversions/month)
- Pro tier (50GB, 500 conversions, Stripe subscription)
- Pro Plus tier (100GB, 2000 conversions)
- Enterprise tier (custom limits)
- API key authentication
- **Email verification on sign-up** — see below

### Email Verification on Sign-up

Registering creates an **unverified** account and emails a single-use
activation link. An unverified account is refused at sign-in with
`403 {"detail": {"code": "EMAIL_NOT_VERIFIED", "email": "…", "message": "…"}}`.
The SPA turns that into a "check your inbox" screen with a resend button rather
than a generic credentials error.

Flow: `POST /api/users/register` → email → user clicks
`{APP_BASE_URL}/verify-email?token=…` → `POST /api/users/verify-email`
(`{"token": "…"}` → `{ok, already_verified, username, message}`) →
sign-in succeeds. `POST /api/users/resend-verification` (`{"email": "…"}`)
issues a new link and always answers `202` so it cannot be used to enumerate
accounts — as does verification itself, whose error message is deliberately
identical for a forged, expired, and already-used token.

Token handling: 32 CSPRNG bytes (`secrets.token_urlsafe`), stored **only** as a
SHA-256 digest (a database leak cannot be replayed to verify accounts),
single-use (cleared on success), and expiring after
`EMAIL_VERIFICATION_TTL_HOURS`. Resends are throttled by
`EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS` and both endpoints share the strict
auth rate-limit bucket.

**Delivery is required for enforcement to apply.** With no transport configured
(`EMAIL_BACKEND` resolving to `console`) the API logs an ERROR at boot and the
sign-in gate stays **open**: refusing sign-in for a link that can never arrive
would lock out every new sign-up permanently. Accounts are still created
unverified, so enforcement switches on by itself as soon as `RESEND_API_KEY` (or
`SMTP_HOST`) is set. `EMAIL_VERIFICATION_REQUIRED=false` disables the gate
explicitly, as an operational escape hatch if delivery breaks.

Accounts that existed before this feature were **grandfathered to verified** by
migration `0015_email_verification`, so no pre-existing user is locked out.

### File Library
- **Folders**: signed-in users can create nested folders, rename them, move
  files between folders, and delete folders recursively (files and objects).
- Files are listed per folder (`?folder_id=`), and uploads can target a folder
  directly via `folder_id` on the upload-session request.

### Real-time Progress
- Server-Sent Events (SSE) for conversion progress
- Redis Streams for event distribution
- Progress stages: downloading → converting → uploading → complete

### Security
- **Encryption at rest** (opt-in via `ENCRYPTION_MASTER_KEY`): files in object
  storage are always ciphertext (chunked AES-256-GCM, per-user keys derived
  via HKDF). The worker decrypts inputs before converting and re-encrypts
  outputs; downloads are streamed decrypted through the API. Without the key,
  everything runs in plaintext for minimal overhead.
- JWT authentication with refresh tokens
- API key hashing with SHA-256
- **Rate limiting**: Redis-backed sliding window per IP (in-memory fallback),
  stricter limits on auth endpoints, and per-API-key limits for
  `X-API-Key` traffic
- **Security headers** (X-Content-Type-Options, X-Frame-Options, …)
- **Boot-time validation**: in `ENVIRONMENT=production` the app refuses to
  start with a weak `SECRET_KEY`, wildcard CORS, or plaintext object storage
- **Tier-based upload size limits** enforced at upload verification (413)
- CORS configuration
- Input validation and sanitization

## Quick Start

### Prerequisites
- Python 3.14+
- Docker & Docker Compose (for local development)

### Local Development (with Docker)

```bash
# Clone the repository
git clone <repo-url>
cd "File Converter"

# Copy environment config
cp .env.example .env

# Start all services
docker compose -f deployment/docker/compose.yaml up -d

# The API is available at http://localhost:8000
# Swagger docs at http://localhost:8000/docs
```

For an isolated development stack using Backblaze instead of local MinIO,
configure the Backblaze endpoint, credentials, bucket, and TLS in `.env`, then
run:

```bash
docker compose -f deployment/docker/compose.identity-dev.yaml up --build -d api worker-dev
```

This stack uses its own PostgreSQL and Redis volumes and does not publish their
ports. Its API listens on `127.0.0.1:8000`.

### Local Development (without Docker)

```bash
# Create virtual environment
python -m venv .venv
source .venv/bin/activate

# Install dependencies
pip install uv
uv sync

# Install system dependencies (Ubuntu/Debian)
sudo apt-get install -y libreoffice ffmpeg calibre libcairo2

# Start PostgreSQL and Redis (via Docker)
docker compose -f deployment/docker/compose.yaml up -d postgres redis minio

# Create the Alembic config (point it at your local database)
cp alembic.ini.example alembic.ini

# Run database migrations
alembic upgrade head

# Start the API
uv run uvicorn src.presentation.api.main:app --reload

# In another terminal, start the worker
uv run python -m workers.converter_workers.main

# Optionally, start the cleanup worker (guest data retention)
uv run python -m workers.cleanup_worker.main
```

### Local Development (frontend)

The SPA lives in `web/`. In development it runs on the Vite dev server and
proxies `/api` to the backend, so everything stays same-origin:

```bash
cd web
npm install
npm run dev        # http://localhost:5173  (proxies /api -> http://localhost:8000)
```

Other useful scripts: `npm run lint`, `npm test` (Vitest), `npm run build`
(production bundle in `web/dist`). The backend keeps its default localhost
origins in `ALLOWED_ORIGINS` so this works with no extra CORS configuration.

## Cleanup Worker

The cleanup worker runs as an **independent process** from the converter worker
and performs scheduled maintenance on guest data:

| Task | What it removes | Default |
|------|-----------------|---------|
| Guest conversion jobs | Ownerless jobs (`user_id IS NULL`) older than the window, plus their input/output objects | 24 h |
| Expired guest files | `user_files` rows whose `expires_at` has passed, plus their objects | 24 h |
| Temp objects | Objects under the `temp/` prefix older than the window | 1 h |
| Job history | Conversion records older than the archive window, releasing their objects | 30 d |

Retention windows are configurable via `CLEANUP_INTERVAL_SECONDS`,
`GUEST_JOB_RETENTION_HOURS`, `GUEST_FILE_RETENTION_HOURS`,
`TEMP_FILE_RETENTION_HOURS` and `JOB_ARCHIVE_AFTER_DAYS`.

## API Documentation

Full OpenAPI documentation is available at `/docs` when the server is running.

### Key Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/users/register` | **Served by `transform-identity`** (see `docs/identity-split.md`) |
| POST | `/api/users/verify-email` | **Served by `transform-identity`** |
| POST | `/api/users/resend-verification` | **Served by `transform-identity`** |
| POST | `/api/users/token` | **Served by `transform-identity`** (RS256 token) |
| POST | `/api/users/refresh` | **Served by `transform-identity`** (rotating refresh) |
| GET | `/api/users/me` | **Served by `transform-identity`** |
| GET | `/api/conversions/supported` | List supported conversions |
| POST | `/api/conversions/jobs` | Submit conversion job (returns upload URL) |
| GET | `/api/conversions/jobs/{id}` | Get job status |
| GET | `/api/conversions/jobs/{id}/download` | Stream decrypted output (encryption enabled) |
| POST | `/api/uploads/sessions` | Create upload session |
| POST | `/api/uploads/sessions/{id}/verify?job_id=` | Verify upload and enqueue job |
| GET | `/api/v1/files` | List files (filter by `folder_id` query param) |
| POST | `/api/v1/files/folders` | Create a folder (nest with `parent_id`) |
| GET | `/api/v1/files/folders` | List root-level folders |
| GET | `/api/v1/files/folders/{id}` | Folder contents (subfolders + files) |
| PATCH | `/api/v1/files/folders/{id}` | Rename a folder |
| DELETE | `/api/v1/files/folders/{id}` | Delete folder recursively (files + objects) |
| POST | `/api/v1/files/{id}/move` | Move a file into a folder (or root) |
| GET | `/api/v1/files/{id}/download` | Get download URL (or stream endpoint when encrypted) |
| GET | `/api/v1/files/{id}/stream` | Stream decrypted file content (encryption enabled) |
| GET | `/api/v1/events/jobs/{id}` | SSE stream of real-time job progress |
| GET | `/api/v1/subscription/plans` | List plans |
| POST | `/api/v1/subscription/checkout` | Create Stripe checkout session |
| GET | `/api/v1/subscription/status` | Current subscription status |
| GET | `/api/v1/credits/balance` | Credit balance |
| GET | `/api/v1/credits/history` | Credit transaction history |
| POST | `/api/v1/credits/purchase` | Purchase credits (Stripe) |
| POST | `/api/v1/api-keys` | Generate API key (hashed in DB) |
| GET | `/api/v1/user/dashboard` | Real usage dashboard |
| POST | `/api/v1/webhooks/stripe` | Stripe webhook (subscriptions) |
| GET | `/metrics` | Prometheus metrics |
| GET | `/health`, `/ready` | Liveness / readiness probes |

### Authentication

- **JWT**: send `Authorization: Bearer <token>` (obtained from `/api/users/token`).
- **API keys**: send `X-API-Key: tr_<key>` (obtained from `POST /api/v1/api-keys`).

## Configuration

All configuration is via environment variables (see `.env.example`):

| Variable | Required | Description |
|----------|----------|-------------|
| `ENVIRONMENT` | No | `development` (default) or `production` — production enforces safety checks at boot |
| `SECRET_KEY` | Yes | JWT signing secret (>=32 chars, non-default in production) |
| `DATABASE_URL` | Yes | PostgreSQL connection string |
| `REDIS_URL` | Yes | Redis connection string |
| `BACKBLAZE_*` | Yes | S3-compatible storage credentials |
| `BACKBLAZE_USE_SSL` | No | `true` for HTTPS endpoints (AWS S3/B2), `false` for local Minio (required `true` in production) |
| `RUN_MIGRATIONS` | No | Run migrations at startup (default `true`); disable for one-shot migration deployments |
| `STRIPE_SECRET_KEY` | No | Stripe API key for payments |
| `STRIPE_WEBHOOK_SECRET` | No | Stripe webhook signing secret |
| `STRIPE_PRICE_*` | No | Stripe price IDs for subscription checkout |
| `STRIPE_SUCCESS_URL` / `STRIPE_CANCEL_URL` / `STRIPE_CREDIT_*` / `STRIPE_PORTAL_RETURN_URL` | No | Where Stripe sends the user back after Checkout / Customer Portal. **Must point at the SPA origin** in production |
| `ALLOWED_ORIGINS` | Yes in production | JSON list of browser origins allowed to call the API. Must include the SPA origin. Wildcard `"*"` is refused at boot in production |
| `S3_CORS_ALLOWED_ORIGINS` | Yes when uploading from a browser | JSON list of origins allowed to `PUT`/`GET` directly against object storage. Must include the SPA origin |
| `FRONTEND_DIST_DIR` | No | **Deprecated / no-op.** The API no longer serves the SPA; the value is never read. Retained only so an environment that still sets it does not fail boot |
| `ENCRYPTION_MASTER_KEY` | No | Fernet key for file encryption |
| `EMAIL_BACKEND` | No | `auto` (default) / `console` / `smtp` / `resend`. `auto` picks Resend when `RESEND_API_KEY` is set, else SMTP when `SMTP_HOST` is set, else the log-only `console` transport. Naming a transport whose credentials are missing is a startup error |
| `EMAIL_FROM_ADDRESS` / `EMAIL_FROM_NAME` | No | Envelope sender. The address must be on a domain verified with your provider |
| `EMAIL_REPLY_TO` | No | Optional monitored Reply-To (left unset rather than pointed at an unread mailbox) |
| `RESEND_API_KEY` | No | Resend API key (enables `resend`) |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` | No | Any SMTP relay — SendGrid, Postmark, Mailgun, SES, Google Workspace. `SMTP_USE_STARTTLS` (587) and `SMTP_USE_SSL` (465) are mutually exclusive |
| `APP_BASE_URL` | Yes in production | Public SPA origin used to build verification links. A `localhost` value is logged as an ERROR in production because the links would be unusable |
| `EMAIL_VERIFICATION_TTL_HOURS` | No | Verification link lifetime (default 24) |
| `EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS` | No | Minimum gap between resends for one account (default 60) |
| `EMAIL_VERIFICATION_REQUIRED` | No | `true` (default) blocks unverified sign-in *when a transport is configured*; `false` disables the gate entirely |

### Frontend Configuration (`web/`)

The SPA is configured at **build** time (see `web/.env.example`):

| Variable | Description |
|----------|-------------|
| `VITE_API_BASE_URL` | Base URL of the API **including the `/api` prefix**. Defaults to `/api` (local dev via the Vite proxy). For production use the API origin, e.g. `https://transform-api-7b3g.onrender.com/api` |

`web/.env.development` sets `/api` (proxied to `localhost:8000`).
`web/.env.production` carries the deployed API origin as a fallback; the static
host's build environment variable always wins over it.

### Production Checklist

- Set `ENVIRONMENT=production`, a strong `SECRET_KEY` (>=32 random chars), and
  explicit `ALLOWED_ORIGINS` (no `*`) — the app refuses to boot otherwise.
- **Add every SPA origin** (`https://transform-to.com`, the canonical custom
  domain, plus `https://transform-web.onrender.com` which still serves the site)
  to both `ALLOWED_ORIGINS` and `S3_CORS_ALLOWED_ORIGINS`, otherwise every
  browser call from the deployed UI fails the CORS preflight (and direct
  uploads are blocked).
- **A deployed origin also has to be pinned in code**, not just in the env:
  `ALWAYS_ALLOWED_ORIGINS` in
  `src/infrastructure/adapters/storage/cors.py`. The bucket holds ONE rule set
  rewritten on every boot by whichever process starts last — including a
  developer's machine — so an env var alone loses the origin again as soon as a
  localhost-only config boots, and the failure is invisible (a bare 403 from
  object storage, nothing in the API logs). Verify what the bucket actually
  allows with `python -m src.infrastructure.adapters.storage.cors --check`.
- Point all `STRIPE_*_URL` settings at the SPA origin, e.g.
  `https://transform-to.com/app/billing?checkout=success`.
- **Configure email delivery and `APP_BASE_URL`, or email verification stays
  suspended.** Set `RESEND_API_KEY` (or `SMTP_HOST` + the `SMTP_*` settings) and
  `APP_BASE_URL=https://transform-to.com`. Until then the API logs an
  ERROR at boot and *allows* unverified sign-in, so new accounts work but are
  never actually verified. `EMAIL_FROM_ADDRESS` must be on a domain verified
  with your provider or the send is rejected. Confirm what took effect from the
  boot log line `Email transport: <backend> (verification gate <state>)`.
- Set `BACKBLAZE_USE_SSL=true` with an HTTPS storage endpoint.
- Run migrations as a one-shot step (`RUN_MIGRATIONS=false` on replicas), or
  rely on the startup migration with a single API replica.
- Put the API behind Nginx/TLS; failed conversion jobs are copied to the
  `conversion_jobs:dead` Redis stream for replay/inspection.

## Project Structure

```
src/
├── domain/              # Business logic & entities
│   ├── conversions/     # Conversion job entities
│   ├── security/        # API key entities
│   └── subscriptions/   # Subscription & credit entities
├── application/         # Use cases & ports
│   ├── dtos/           # Data transfer objects
│   ├── ports/          # Interface definitions
│   └── services/       # Application services
├── infrastructure/      # External integrations
│   ├── adapters/       # Queue, storage, payment, security
│   ├── auth/           # JWT & password hashing
│   ├── config/         # Settings
│   ├── converters/     # Converter registry & functions
│   └── database/       # ORM models & migrations
├── presentation/        # API layer
│   ├── api/            # FastAPI routers & middleware
│   └── schemas/        # Pydantic request/response models
workers/
├── converter_workers/   # Async worker, processor, dependencies
└── cleanup_worker/      # Guest-data cleanup worker (separate process)
web/                     # React SPA (React 18 + TypeScript + Vite + Tailwind v4)
├── src/                 # App source (api client, pages, components)
├── .env.example         # VITE_API_BASE_URL documentation
└── vite.config.ts       # Dev proxy: /api -> http://localhost:8000
deployment/
├── docker/              # Dockerfile (API + workers) and compose stack
└── ...
render.yaml              # Render Blueprint: transform-api + transform-web
pyrefly.toml            # Static type-checker config (import root + `default` preset)
.github/workflows/       # ci.yml (quality gates) + deploy.yml (both services)
```

## Testing

```bash
# Static type check (the same command CI gates on)
uv run pyrefly check

# Run all tests
uv run pytest

# Run with coverage
uv run pytest --cov=src --cov-report=term-missing

# Run specific test file
uv run pytest tests/unit/domain/test_subscription.py -v
```

### Frontend tests

```bash
cd web
npm run lint          # ESLint
npm test              # Vitest
npm run build         # tsc -b && vite build
```

## Deployment

### Production Considerations
- Use AWS S3 or Backblaze B2 instead of Minio
- Configure a real PostgreSQL instance (RDS, Cloud SQL, etc.)
- Set up Redis with persistence (AOF)
- Use a reverse proxy (Nginx, Caddy) with HTTPS
- Set strong `SECRET_KEY` and `ENCRYPTION_MASTER_KEY`
- Configure proper CORS origins
- Set up monitoring (Prometheus + Grafana, Sentry)

### Render — two services

Production runs two Render services in the `oregon` region, both on the `main`
branch with **Auto-Deploy OFF** (deploys go through CI/CD, never on push):

| Service | Type | Config |
|---------|------|--------|
| `transform-api` | Web service (Docker, free) | Dockerfile `deployment/docker/worker.Dockerfile`, context `.`, command `uv run uvicorn src.presentation.api.main:app --host 0.0.0.0 --port $PORT` |
| `transform-web` | Static site (free) | root dir `web`, build `npm ci && npm run build`, publish `dist`, rewrite `/*` → `/index.html` |

Both are declared in `render.yaml` (Render Blueprint) so the infrastructure is
reproducible. **Review the Blueprint sync diff in the dashboard before
applying**: the API service already exists and is adopted by name.

Ambient URLs:

- API: `https://transform-api-7b3g.onrender.com`
- SPA: `https://transform-to.com` (custom domain, canonical). The Render host
  `https://transform-web.onrender.com` still serves it, and
  `www.transform-to.com` 301-redirects to the apex.

#### Environment variables

`transform-api` (dashboard-managed secrets; see `.env.example`):

| Variable | Value for production |
|----------|----------------------|
| `ENVIRONMENT` | `production` |
| `ALLOWED_ORIGINS` | `["https://transform-to.com","https://transform-web.onrender.com"]` (plus any localhost origin you still need) |
| `S3_CORS_ALLOWED_ORIGINS` | `["https://transform-to.com","https://transform-web.onrender.com"]` |
| `STRIPE_SUCCESS_URL` | `https://transform-to.com/app/billing?checkout=success` |
| `STRIPE_CANCEL_URL` | `https://transform-to.com/app/billing?checkout=cancelled` |
| `STRIPE_CREDIT_SUCCESS_URL` | `https://transform-to.com/app/billing?credits=success` |
| `STRIPE_CREDIT_CANCEL_URL` | `https://transform-to.com/app/billing?credits=cancelled` |
| `STRIPE_PORTAL_RETURN_URL` | `https://transform-to.com/app/billing` |
| `IDENTITY_ISSUER` | `https://transform-identity.onrender.com` (must not be loopback; production refuses to boot on one) |
| `IDENTITY_API_AUDIENCE` | `transform-api` |
| `IDENTITY_INTROSPECTION_CLIENT_ID` / `IDENTITY_INTROSPECTION_CLIENT_SECRET` | The identity service's introspection client credentials — this is what lets `X-API-Key` authenticate with no gateway |
| `INTERNAL_TOKEN` | The same value identity holds (account purge callbacks) |
| `IDENTITY_EDGE_ENABLED` | `true` (default). Single-origin routing — see below. |

> The five `STRIPE_*` and `APP_BASE_URL` values must name the origin the user
> actually sees, or Stripe's post-Checkout redirect and the emailed
> verification/reset links land on the old host.
>
> Do **not** set `FRONTEND_DIST_DIR`; it is a deprecated no-op. Also note that
> `Settings` uses `extra="forbid"`, so a mistyped env var crashes the boot.

`transform-web` (build-time):

| Variable | Value |
|----------|-------|
| `VITE_API_BASE_URL` | `https://transform-api-7b3g.onrender.com/api` |

#### Single-origin routing (no perimeter gateway)

The browser must reach two services: `transform-api` for files, conversions and
billing, and `transform-identity` for sign-in, profile, API keys and the MCP
consent screen. Production has **one** public web service, so the API serves
both: `src/presentation/api/identity_edge.py` streams an explicit allow-list of
identity-owned path prefixes to `IDENTITY_ISSUER` and serves everything else
locally.

```
browser ──▶ transform-to.com (static SPA)
              │  fetch https://transform-api-7b3g.onrender.com/api/…
              ▼
        transform-api ── /api/users*, /api/v1/api-keys*, … ──▶ transform-identity
                     └── everything else ──▶ local handlers
```

Consequences to keep in mind:

- **No second origin, no extra CORS entry.** The API evaluates CORS for the SPA
  origin it already allow-lists; identity never sees the browser.
- **API keys work without a gateway.** `X-API-Key` is introspected by the API
  itself when `IDENTITY_INTROSPECTION_CLIENT_ID`/`_SECRET` are set. A deployment
  missing them refuses keys rather than accepting them.
- **The prefix list is the security boundary.** Only identity's contracted SPA
  paths are forwarded; `/internal/*` is unreachable from the browser. Change
  `IDENTITY_EDGE_PREFIXES` only alongside a contract change.
- **Operating a real gateway instead** (the Compose nginx perimeter) is still
  supported: set `IDENTITY_EDGE_ENABLED=false` so the split is done once.
- The boot log states which mode is active; a production boot with a loopback
  `IDENTITY_ISSUER` fails instead of deploying a dead sign-in.

#### Deploy & rollback

Deploys are driven by `.github/workflows/deploy.yml`:

1. `verify` re-runs `ci.yml` (`Backend (pytest)` + `Frontend (lint, test, build)`)
   on the exact commit — a deploy cannot proceed if tests fail.
2. `deploy-api` POSTs the `transform-api` deploy hook.
3. `deploy-web` POSTs the `transform-web` deploy hook.

Each deploy job requires its own repository/environment secret:

| Secret | Service |
|--------|---------|
| `RENDER_PROD_DEPLOY_HOOK` | `transform-api` |
| `RENDER_WEB_DEPLOY_HOOK` | `transform-web` |

Create each hook in Render → service → **Settings → Deploy Hook**, and store the
full URL. A missing or malformed hook fails the job loudly (it is never silently
skipped).

Rollback: in the Render dashboard open the service → **Events** → pick the last
known-good deploy → **Rollback**. (Free static sites and web services both
retain deploy history.) Reverting the commit on `main` and letting CI/CD run is
equally valid, and keeps the repository the source of truth.

### Kubernetes Deployment
```bash
# The docker images can be deployed to any Kubernetes cluster
# Use ConfigMaps for configuration and Secrets for sensitive data
# Horizontal Pod Autoscaling is recommended for workers
```

## License

BSD 3-Clause License - see LICENSE file.
