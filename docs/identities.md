# Identities and link tokens

How this server binds an HTTP client to an Intervals.icu account **without**
baking that account into the process, and without putting Intervals API keys in
a knowledge store.

## The problem

Funnel (public HTTPS) is required for Claude.ai / Claude iOS: Anthropic’s cloud
calls the MCP URL, not your phone. MCP has no protocol login. If the process
always uses `INTERVALS_ICU_API_KEY` from `.env`, two bad outcomes follow:

1. Anyone who finds the Funnel URL is you, on Intervals.icu.
2. The daemon is permanently one Intervals.icu account, not a gateway that can
   select an identity per client.

A knowledge store holding the Intervals API key would violate isolation (goals
and racing identity live there; API secrets and CTL numbers do not).

## What a link token is

A **link token** is a long random secret that means “use *this* Intervals.icu
identity on *this* MCP.” It is **not** the Intervals Developer API key.

| Secret | Where it lives | Who sees it |
| --- | --- | --- |
| Intervals.icu API key + athlete id | Host `.env` and/or `identities.json` (mode 600, never git) | This process only |
| Link token | Same host files **and optionally** a knowledge store as a personal secret | HTTP client (Claude connector header) and, if you choose, that store |

Rotate the link token without rotating the Intervals API key. Revoke one
identity without taking the process down.

## How HTTP selects an account

When HTTP auth is active, every request must send:

```
Authorization: Bearer <link_token>
```

or `X-Intervals-Link: <link_token>`, or `?link=<link_token>` on the URL for
clients that cannot set headers (Claude custom connectors without the Request
headers beta). Headers win if both are present. The server removes `link`
from the query string before anything logs it.

The ASGI gate (`http_auth.py`) maps the token to credentials **before** MCP
runs. Wrong or missing token → **401**. Tool handlers then use that identity’s
API key (`identity.py` + `ConfigMiddleware`).

stdio (local Cursor `uvx`) never uses this gate. It keeps using `.env`.

With [Sign in with Intervals.icu](#sign-in-with-intervalsicu-oauth) on,
FastMCP's auth answers unauthenticated requests instead of this gate, and link
tokens are still accepted.

### `INTERVALS_ICU_HTTP_AUTH`

| Value | Behavior |
| --- | --- |
| `auto` (default) | Require a bearer **only if** at least one link token is configured |
| `link_token` | Always require a bearer on HTTP (even if you forgot to configure tokens — every call 401s) |
| `off` | Never require a bearer. Tailnet Serve is then the only gate. Do not Funnel. |

### Single identity (typical)

In host `.env`:

```
INTERVALS_ICU_API_KEY=...
INTERVALS_ICU_ATHLETE_ID=i...
INTERVALS_ICU_LINK_TOKEN=<openssl rand -hex 32>
INTERVALS_ICU_HTTP_AUTH=auto
```

That token maps to the `.env` API key.

### Several identities

`INTERVALS_ICU_IDENTITIES_FILE=/home/you/intervals-icu-mcp/deploy/host.local/identities.json`

```json
{
  "identities": [
    {
      "name": "personal",
      "link_token": "long-random-a",
      "intervals_icu_api_key": "...",
      "intervals_icu_athlete_id": "i111"
    },
    {
      "name": "coached-athlete",
      "link_token": "long-random-b",
      "intervals_icu_api_key": "...",
      "intervals_icu_athlete_id": "i222"
    }
  ]
}
```

Each Claude (or Cursor) connector is configured with **one** bearer, so it is
one Intervals account. The process is shared.

**Personal API keys are for their owner only.** Intervals.icu's API terms
(3.1, 8.2) say an app used by more than one athlete must use OAuth, not collect
personal API keys. Use several identities for your own account (one link token
per client, say), and put other athletes on
[Sign in with Intervals.icu](#sign-in-with-intervalsicu-oauth). The HTTP server
prints a warning at startup for any identity whose athlete id is not
`INTERVALS_ICU_ATHLETE_ID`.

See `deploy/identities.json.example`.

## Why another MCP cannot “log you in” at request time

Claude.ai (and the iOS app) open **two separate HTTPS connections** from
Anthropic’s cloud: one to each custom connector. The model can *read* a
link token from another MCP. It **cannot** attach that value as an HTTP header
on the Intervals connector. Connector headers are static in Claude’s UI.

So the working design is:

1. Generate a link token on the Intervals host.
2. Paste it into the Claude custom connector as `Authorization: Bearer …`
   (auth = None; the header *is* the login).
3. Optionally store **the same link token** (not the API key) in a knowledge
   store as a personal secret so you remember which identity that Claude
   account uses.

Do **not** add an `icu_bind_session(token)` tool. That would put the secret in
the model’s tool arguments every turn (logs, prompt injection, leakage).

## What not to put in a knowledge store

Never: `INTERVALS_ICU_API_KEY`, athlete id as a credential, CTL/ATL numbers,
race dates as facts (dates are Intervals events).

Allowed: the link token, and racing *why* (intent, limiter, identity).

## Cursor on the tailnet

If a link token is configured, Serve clients must send it too:

```json
{
  "mcpServers": {
    "intervals-icu": {
      "url": "https://<magicdns-host>:8443/mcp",
      "headers": {
        "Authorization": "Bearer <link_token>"
      }
    }
  }
}
```

If you have **no** `INTERVALS_ICU_LINK_TOKEN` and no identities file, HTTP stays
open (`auto`). That is the Serve-only setup.

## Sign in with Intervals.icu (OAuth)

For friends on a shared server, OAuth replaces "send me your API key, here is a
link token". They add the connector URL in Claude, click **Connect**, approve
on Intervals.icu, and are in. Nobody pastes a key or a token.

**How it works.** FastMCP's `OAuthProxy` (`oauth.py`) handles Claude's client
registration, shows a consent page, and sends the athlete to Intervals.icu to
approve. Their Intervals.icu access token is stored encrypted on the host;
Claude gets a token from this server instead. On every request the server asks
Intervals.icu who the token belongs to (`GET /athlete/0`, cached 5 minutes; a 401 from Intervals.icu on any call drops
the cache entry at once, so a disconnected athlete is cut off on the next request) and
calls the API with that athlete's bearer token. The host API key is never used
for them.

**Who may sign in.** Only athletes on the allowlist: the ids in
`INTERVALS_ICU_OAUTH_ALLOWED_ATHLETES` plus the host's own
`INTERVALS_ICU_ATHLETE_ID`. Anyone else who finds the URL gets a 401 after
approving. The server refuses to start with OAuth on and nobody allowed.

**Link tokens keep working.** A link token sent as `Authorization: Bearer`, in
`X-Intervals-Link` or as `?link=` is accepted beside OAuth, so the owner and
non-Claude clients need no change.

| Variable | Meaning |
| --- | --- |
| `INTERVALS_ICU_OAUTH_CLIENT_ID` / `_CLIENT_SECRET` | From Intervals.icu Settings → Apps → Manage App |
| `INTERVALS_ICU_OAUTH_BASE_URL` | Public URL of this server, including any Funnel path, e.g. `https://<magicdns>/intervals-icu` |
| `INTERVALS_ICU_OAUTH_ALLOWED_ATHLETES` | Comma-separated athlete ids that may sign in |
| `INTERVALS_ICU_OAUTH_STATE_DIR` | Where encrypted sign-ins are stored (mode 700). Back it up; deleting it signs everyone out |
| `INTERVALS_ICU_OAUTH_JWT_KEY` | Optional signing/encryption key (`openssl rand -hex 32`); defaults to one derived from the client secret |
| `INTERVALS_ICU_OAUTH_ISSUER_URL` | Optional; defaults to the base URL |
| `INTERVALS_ICU_OAUTH_CLIENT_REDIRECT_URIS` | Optional; defaults to Claude's callbacks |
| `INTERVALS_ICU_PRIVACY_URL` | Privacy notice linked from the consent page; defaults to this repo's `docs/privacy.md`. Point it at your own notice if you run a separate app |

OAuth is on only when the client id, secret and base URL are all set.

**Set the secret with the admin command**, on the host, as the user the
service runs as:

```bash
uv run intervals-icu-mcp admin set-oauth --client-id <client id>
```

It finds the `.env` from the `EnvironmentFile` of `intervals-icu.service`
exactly (`--unit` for another name, `--env-file PATH` where there is no
systemd), asks for the secret only at a hidden prompt, and refuses a value
that is not 32 hex characters, the same value pasted more than once, or the
secret already set. It never prints the secret, only a `sha256:` fingerprint,
and writes the file mode 600. Restart the service afterwards. Without
`INTERVALS_ICU_OAUTH_JWT_KEY`, changing the secret also changes the sign-in
storage key, so every athlete reconnects; the command says so.

**Register the redirect URL** `<base URL>/auth/callback` on the app's Manage
App page in Intervals.icu (exact match, no wildcards).

**Scopes requested** follow the tool profile. `coaching`:
`ACTIVITY:WRITE,WELLNESS:WRITE,CALENDAR:WRITE,LIBRARY:READ,SETTINGS:READ`.
`full` adds `LIBRARY:WRITE` and `SETTINGS:WRITE`. A call the sign-in did not
grant returns "this Intervals.icu sign-in did not grant access".

**API terms.** Intervals.icu's [API terms](https://www.intervals.icu/api-terms/)
apply to the registered app. In short: publish a privacy notice and contact
route (`docs/privacy.md`; keep the app's description and contact details on the
Manage App page current), request only the scopes you use, keep the client
secret and the state directory out of git, report a suspected breach to
support@intervals.icu within 24 hours where possible, and back off on HTTP 429
(the client retries a short `Retry-After` up to twice, then reports the wait).

**Removing someone.** Take their id off the allowlist and restart the
service. They can also disconnect the app in Intervals.icu under Settings →
Apps. Intervals.icu issues no refresh tokens; if it expires a token, Claude
gets a 401 and the athlete reconnects.

**Funnel path.** When this server is mounted at `/intervals-icu` and another
service owns the root of Funnel 443, Claude cannot find the sign-in documents:
they live at the host root, not under the path. The 401 points Claude to
`/.well-known/oauth-protected-resource/intervals-icu/mcp`, and the issuer
`<base URL>` is looked up at `/.well-known/oauth-authorization-server/intervals-icu`.
Both return 404 from the root service. Route just those two paths to this
server on the **host that runs it** (not the laptop you type on):

```bash
sudo tailscale funnel --bg --https=443 --set-path=/.well-known/oauth-protected-resource/intervals-icu http://127.0.0.1:8788/.well-known/oauth-protected-resource/intervals-icu
sudo tailscale funnel --bg --https=443 --set-path=/.well-known/oauth-authorization-server/intervals-icu http://127.0.0.1:8788/.well-known/oauth-authorization-server
```

The second one maps to the server's root `/.well-known/oauth-authorization-server`
because that is where it serves the document. Check both from outside:

```bash
curl -s https://<magicdns>/.well-known/oauth-protected-resource/intervals-icu/mcp
curl -s https://<magicdns>/.well-known/oauth-authorization-server/intervals-icu
```

The first names `authorization_servers: ["<base URL>"]`; the second has
`authorization_endpoint: "<base URL>/authorize"`. The root service keeps every
other path. Remove a route with the same command and `off` in place of the
target. Serving this server at the Funnel root, or on its own hostname,
avoids the extra routes (backlog 8.11).

## Isolation between athletes

Every tool and the `intervals-icu://athlete/profile` resource call Intervals.icu
with the bearer's identity, never the host `.env`. In-process caches are keyed
by a fingerprint of the API key plus the athlete id. Tool profile and delete
mode stay process-wide: every identity on one server gets the same tool set.
`tests/test_identity_isolation.py` enforces this; `CLAUDE.md` has the rule for
contributors.
