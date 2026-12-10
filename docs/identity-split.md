# Identity split: `transform-identity` + `transform-api`

Authentication, user profiles, API keys, and the MCP OAuth authorization server
moved to the [`transform-identity`](https://github.com/Michex111/transform-identity)
service. This document is the transform-api side of that split.

## What moved

| Concern | Now owned by | transform-api |
| --- | --- | --- |
| Users, profiles, avatars, phone | identity | reads `sub` from a verified token |
| Passwords, email verification, reset | identity | — |
| API keys (prefix + hash + cache) | identity | trusts gateway-attested `X-Auth-*` |
| Access/refresh tokens, JWKS, OIDC | identity | verifies RS256 locally via JWKS |
| MCP OAuth clients/grants/codes/tokens | identity | introspects grants, enforces tools |
| MCP folder/history scope | **transform** | `mcp_grant_folder_scope` |
| Jobs, files, folders, credits, billing | **transform** | unchanged |

## Request authentication

`src/presentation/api/dependencies/auth_dependencies.py` returns a
`transform_identity_client.Principal` (it exposes `.id`, which is all the routers
used). Resolution order:

1. **Gateway attestation** — `X-Auth-Subject`/`X-Auth-Key-Id`/`X-Auth-Method`
   are trusted only when `X-Gateway-Auth` matches `GATEWAY_SHARED_SECRET` in
   constant time. The gateway obtains them from `POST /oauth/introspect`.
2. **Bearer JWT** — verified locally against the identity JWKS. No database
   read and no call to identity on the request path.
3. **Legacy HS256** — optional cutover path, bounded by
   `LEGACY_HS256_EXPIRES_AT` (mandatory in production when enabled).
4. Otherwise `401`.

Audiences are deliberately split: the REST API accepts
`IDENTITY_API_AUDIENCE`; the MCP resource server accepts only
`IDENTITY_MCP_AUDIENCE` (default: the MCP resource URL). An agent token minted
for `/mcp` therefore cannot call account endpoints.

## MCP

- `transform-api` is a **resource server only**. It advertises identity as the
  authorization server in `/.well-known/oauth-protected-resource`.
- Tokens are verified through identity introspection and cached briefly, so a
  pause/revoke takes effect on the next introspection rather than at token
  expiry.
- Folder/history policy is stored locally in `mcp_grant_folder_scope` and
  enforced in the toolbox. A `FOLDER` binding with no folder denies everything.
- Transform-local upload/download capability tokens still use `SECRET_KEY`;
  that secret no longer authenticates anyone. A capability is bound to the
  **grant**, not the access token, and every redemption re-reads both halves of
  the grant (identity's `oauth_grants` row via the read-only projection, and the
  local folder binding), so pausing, revoking or narrowing a connection stops a
  link that is already in the user's hands.

## Account deletion

1. Identity verifies the password and `DELETE` confirmation.
2. Identity calls `POST /internal/accounts/{id}/purge` on transform with
   `X-Internal-Token`. The purge is idempotent and deletes only transform-owned
   rows (jobs, files, folders, credits, subscriptions, settings, quota, MCP
   folder scope).
3. Identity deletes the `users` row, which cascades to its own tables.
4. If the purge fails, identity returns `503 ACCOUNT_PURGE_FAILED` and leaves
   the account intact for a retry.

## Internal endpoints (never routed publicly)

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/internal/accounts/{user_id}/purge` | Idempotent transform-owned delete |
| GET | `/internal/mcp/folders?user_id=` | Folder options for the consent screen |
| GET/PUT | `/internal/mcp/grants/{grant_id}/folder-scope` | Read/write the local binding |
| DELETE | `/internal/mcp/grants/{grant_id}` | Drop the binding on revocation |

All require `X-Internal-Token`; an unset token denies (503), never allows.

## Configuration

See `.env.example`:

```
IDENTITY_ISSUER
IDENTITY_API_AUDIENCE
IDENTITY_MCP_AUDIENCE
IDENTITY_JWKS_URL                  # optional, derived from the issuer
IDENTITY_INTROSPECTION_URL         # optional, derived from the issuer
IDENTITY_INTROSPECTION_CLIENT_ID
IDENTITY_INTROSPECTION_CLIENT_SECRET
IDENTITY_INTERNAL_BASE_URL         # gateway denies /internal/ on the public issuer
GATEWAY_SHARED_SECRET
INTERNAL_TOKEN
TRANSFORM_INTERNAL_BASE_URL
LEGACY_HS256_SECRET / LEGACY_HS256_EXPIRES_AT   # cutover only
```

Retired: `ALGORITHM`, `ACCESS_TOKEN_EXPIRE_MINUTES`, `REFRESH_TOKEN_EXPIRE_DAYS`,
`EMAIL_*`, `SMTP_*`, `RESEND_*`, `SMS_*`, `TWILIO_*`, `PHONE_VERIFICATION_*`,
`PASSWORD_RESET_*`. `Settings` ignores unknown variables so a stale deployment
still boots; delete them from the environment afterwards.

## Migrations

| Revision | Purpose |
| --- | --- |
| `0029_user_settings` | Transform-owned preferences, copied from `users` |
| `0030_user_quota` | Lock anchor that replaced the `users` row lock |
| `0031_mcp_grant_folder_scope` | Folder/history binding keyed by `grant_id` |
| `0032_release_auth_tables` | Documentation only, no destructive drops |

Identity's own chain adopts the existing `users`/`api_keys`/`mcp_*` tables
idempotently. Run identity migrations first, then these.

## Cutover

1. Deploy identity and run its migrations.
2. Point the gateway at identity for `/api/users*`, `/api/v1/api-keys*`, OIDC
   paths, and the legacy connected-apps path.
3. Deploy this branch. Keep `LEGACY_HS256_SECRET` for up to one access-token
   lifetime so live sessions drain, with `LEGACY_HS256_EXPIRES_AT` bounding it.
4. After the window, remove the legacy secret.

**Known limitation:** pre-split *refresh* tokens were stateless HS256 and are not
accepted by identity, so clients must sign in once after the cutover. Access
tokens are covered by the legacy window; refresh tokens are not.
