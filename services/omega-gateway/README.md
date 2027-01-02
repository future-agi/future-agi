# Omega gateway

The Omega gateway (`services/omega-gateway`, not the agentcc LLM gateway on
port 8090) is the one door from this install to Omega EE, Future AGI's
separate agent platform: the UI's Omega pages and programs with a personal API
key call `/omega/api/...` on the UI's origin, and the gateway checks the
caller, forwards only the routes in its route manifest to Omega EE, and
refuses the rest.

**Optional self-host Compose stack.** The core Standalone, Distributed and
production Compose files do not start this gateway automatically; an optional
self-host Compose file lives at `services/omega-gateway/docker-compose.selfhost.yml`
using `OMEGA_GATEWAY_MODE=local-container` (binds `0.0.0.0` inside the container
with host ports published on `127.0.0.1`, bundles Redis, requires
`OMEGA_ASSERTION_JWKS_FILE` and `OMEGA_GATEWAY_ROUTE_POLICY_FILE`, and configures
`OMEGA_GATEWAY_TRUSTED_PROXIES` for reverse-proxy deployments alongside Django's
`OMEGA_SESSION_TRUSTED_PROXIES`). On Kubernetes the Helm chart runs it only when
enabled. Without a gateway, the UI answers `GET /omega/api/healthz` with
`{"live":false}` and the rest of `/omega/` with `404`. Nothing else in Future AGI
needs the gateway.

**When you need it.** Only when you run Omega EE (a separate deployment, not
in this repository) and want to use it through this install.
[Add Omega with the installer](../../deploy/README.md#add-omega-with-the-installer)
sets up all of it on one machine.
[Connect Omega to Future AGI](../../deploy/CONNECT-OMEGA.md) has the whole path
for an Omega EE on another machine: the signing key pair, the backend's session
exchange, each service's settings, and a check that names what is wrong. Which
organizations may use which product is in
[INSTALLATION.md](../../INSTALLATION.md#sandboxes-on-omega-ee-optional).

To run the gateway by itself (Node.js 22 or newer), copy
`config/local.env.example`, fill it in, and start it from the checkout root with
`node --env-file="$HOME/omega-gateway.env" services/omega-gateway/src/server.mjs`.
It listens on port `8088`, and `GET /healthz` answers `{"live":true}`. That file
is for a Future AGI and an Omega EE on this machine. For an Omega EE on another
one, use the gateway's settings in the last table of
[Connect Omega to Future AGI](../../deploy/CONNECT-OMEGA.md#without-the-compose-overlay).

In detail: it fails closed. The browser calls
`/omega/api/<route>`; the gateway admits only the routes in the route manifest and, on every
route but the [channel routes](#channel-routes-the-conversations-computer), sends EE
exactly one credential: a customer host assertion minted by FutureAGI's
`POST /accounts/omega/session-exchange/`.

## Request path

Each step is its own module under `src/`.

1. **Trace and request id** (`trace.mjs`). An inbound W3C `traceparent` is continued, or a
   trace starts. The trace id is the `x-request-id` the browser sees and the `requestId` in
   every error body; Django and EE receive the same trace as children of the gateway span.
2. **Probes and drain** (`lifecycle.mjs`). `/healthz` is liveness. `/readyz` is ready only when
   EE's readiness path answers HTTP 200 with an `application/json` object containing
   `status: "ready"` and `ready: true` (at most 64 KiB), and the unauthenticated session
   exchange GET answers 401 (cached 2 s). Redirects and other responses fail closed.
   While draining, new requests get `503 omega_gateway_draining`.
3. **Route decision** (`routes.mjs`, `manifest.mjs`, `manifest-source.mjs`). Generated from the
   Console route manifest that the gateway loads **at runtime from the EE daemon it fronts**
   (see [Route manifest from EE](#route-manifest-from-ee)); this repository holds no copy of EE's
   route list. Default deny: a method and path with no `routes` entry in the loaded manifest is
   `403 route_not_allowed` (reason `route_not_in_manifest`), and while no manifest is loaded every
   Console route is. Every `eeOnly` family is closed because the manifest admits none of them to
   a browser. Paths are
   matched raw after the `%` rule: `%20` opens, an encoded `/ \ . %`, NUL or control character
   is refused, as are `//`, `.` and `..` segments, an encoded unreserved character (`A-Z a-z
0-9 - . _ ~`, which `encodeURIComponent` never produces: an encoded first letter would
   otherwise spell a literal segment past a parameter pattern) and `#` (fetch would cut the path
   there). A request target containing `#` anywhere is `400 bad_request_target`. EE's
   `hostPathEncodingAllowed` does not have the last two refusals yet; until it
   does, this gateway is the stricter wall.

   **Hidden features** (manifest `hidden`). The features that list names are not shown in the
   Console, and EE's embedded Console registry (`shownFeatures.ts`) reads the same list, so
   screens and routes are one switch. Their routes keep their manifest classes; after the credential, the product wall and the rate limit,
   and before the role floor, the gateway answers each of them `404` in EE's own envelope
   (`schemaVersion`, `error: { code: "not_found", message }`, `code`, `message`, `request_id`),
   the body EE gives an Integrations app that is not offered, for every role, and never forwards
   it (refusal reason `feature_hidden`). EE's own route wall answers them the same way. Deleting a
   feature's entry from EE's manifest brings its routes back at their role floor.

4. **Credential** (`credential.mjs`). Either:

   - `Authorization: Bearer omega_delegate_…`: a customer assertion minted elsewhere (the Console
     key pool). It is checked (audience `omega-squad`, role owner/admin/member, lifetime at most
     45 s and unexpired, replay ids, signature against `OMEGA_ASSERTION_JWKS_FILE`) and forwarded
     once, unchanged. `X-Organization-Id`/`X-Workspace-Id`, if sent, must match its claims
     (`403 omega_scope_mismatch`).
   - `Authorization: Bearer <FutureAGI browser token>`: exchanged for a fresh assertion. Django's
     refusals keep their meaning: a viewer is `403 omega_viewer_not_admitted`, a throttled user
     `429` with Django's `Retry-After`, an unreachable or failing issuer `503
omega_issuer_unavailable`; any other refusal is `401 omega_session_unavailable`.

   Either way the caller is proven, admitted (step 5) and limited **before the body is read**, so
   a stranger can never make the gateway buffer an upload. If reading a slow upload left a
   browser-token key with under 20 s, it is minted again before it goes to EE. A presented
   assertion cannot be minted again: if it expired while its upload was read, it is refused
   `401 omega_assertion_rejected` with reason `expired_assertion` (the code the Future AGI
   client retries with a fresh key) and never forwarded. A presented assertion that is still
   valid when the body ends is forwarded as is, so a key with a few seconds left can still
   expire on its way to EE; streaming the body to EE is the full fix (owed).

5. **Role floor and rate limit** (`routes.mjs`, `ratelimit.mjs`). The route's manifest `role`
   floor is checked against the assertion (`403 omega_role_not_permitted`), then one token is
   taken from every bucket of the route's rate class:

   | Class          | Limit                                         | Keyed on                                                                          |
   | -------------- | --------------------------------------------- | --------------------------------------------------------------------------------- |
   | `read`         | 30/s, burst 60                                | user and workspace                                                                |
   | `write`        | 5/s, burst 10                                 | user and workspace                                                                |
   | `model-start`  | 20/min per user **and** 120/min per workspace | user and workspace; workspace                                                     |
   | `public-share`    | 60/min                                        | client IP (closed by default; `OMEGA_GATEWAY_PUBLIC_SHARE` opens it)              |
   | `trigger-ingress` | 60/min                                        | client IP and trigger route (`client-ip.mjs`)                                     |
   | `channel`         | 40/s, burst 120                               | user and workspace of the key that minted the channel token (channel routes only) |

   **Trusted reverse proxies (Caddy / nginx / ingress).** By default the gateway uses the socket
   peer address as the client IP so direct callers cannot spoof `X-Forwarded-For`. Behind a
   reverse proxy (such as Caddy or nginx on loopback, or a Kubernetes ingress), set
   `OMEGA_GATEWAY_TRUSTED_PROXIES` (or `TRUSTED_PROXY_CIDRS`, e.g. `127.0.0.1/32,::1/128`) so
   the gateway extracts the real client IP right-to-left from `X-Forwarded-For` when the peer
   matches a trusted CIDR. If `X-Forwarded-For` arrives while no trusted proxy CIDR or hop count
   is configured, the gateway ignores the header and emits one
   `omega-gateway.untrusted-forwarded-for` warning log line.

   Over the limit: `429 omega_rate_limited` with `Retry-After` and `retryAfterSeconds`. Buckets
   live in Redis (`ratelimit-redis.mjs`, one Lua script on Redis's clock), so a limit holds
   across replicas. The connection is opened at start. If Redis fails or misses its 150 ms
   command deadline, each class does what this table says:

   | Class                  | Redis down or wedged                                                                                                                   |
   | ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
   | `read`                 | this replica's own buckets (reads keep working; the limit is per replica for the outage)                                               |
   | `public-share`         | the same as `read` (it is a read, and the class is closed by default)                                                                  |
   | `channel`              | the same as `read`: a channel token is only known to the replica that carried its mint, so its requests already reach that one replica |
   | `write`, `model-start` | refused: `503 omega_rate_limit_unavailable`, reason `rate_store_unavailable`, `Retry-After: 2`; nothing reaches EE                     |
   | any other class        | refused (fail closed)                                                                                                                  |

   Fallbacks and refusals are counted (`rateLimiter.stats`) and each logged at most once a
   minute. `/readyz` deliberately does not include Redis: an outage stops writes and model
   starts, it does not take the gateway (and its reads) out of service. The outage cases are
   tested in `test/ratelimit.test.mjs` and `test/ratelimit-redis.test.mjs`.

6. **EE** (`upstream.mjs`). What the route decision matched is what EE receives: if the URL fetch would send
   has any other path (a character the URL parser re-encodes, a dot segment, a fragment), the
   request is `400 bad_request_target` and nothing is sent. Only `accept`, `content-type`, `idempotency-key`, `if-match`,
   `if-none-match`, `last-event-id`, `mcp-protocol-version`, `mcp-session-id` and the trace context reach EE beside the assertion. Bodies
   follow the manifest `body` class (`none` forwards nothing, `json` is capped at
   `OMEGA_MAX_BODY_BYTES`, `bundle` at `OMEGA_MAX_BUNDLE_BYTES`). The `timeout` class bounds
   the wait for EE's response headers (`read` and `stream` 15 s, `write` 30 s, `model` 35 s);
   after that every response is **piped** with backpressure, never buffered, and a browser that
   leaves cancels the EE stream. Responses are `no-store` and carry `server-timing: mint, gw, ee`.

## Route manifest from EE

The gateway enforces EE's own Console route manifest, fetched from EE at runtime, so a route EE
adds is admitted as soon as EE serves it, and no route list lives in this public repository.

- **Endpoint.** `GET /host/console-route-manifest` on `OMEGA_REMOTE_BASE_URL` (the forward
  target). EE answers `200` with `{"schemaVersion":"console-route-manifest/v1","sha256":"<hex>",
"manifest":{...}}`, `ETag: "<sha256>"` and `Cache-Control: no-store`, or `304` to a matching
  `If-None-Match`.
- **Signature.** The scheme and secret of EE's host events, over an empty body:
  `x-omega-host-signature: t=<unix seconds>,kid=<key id>,v1=<hex HMAC-SHA256>` over the ASCII
  text `"<t>.GET /host/console-route-manifest"`. The key is one entry of the JSON file named by
  `OMEGA_HOST_EVENTS_SECRETS_FILE`, the same setting EE reads (`{"schemaVersion":
"omega-host-events-secrets/v1","keys":[{"keyId","secret"}]}`, 1 to 8 keys, unique `keyId`s,
  each secret at least 32 UTF-8 bytes): the first key, or the one
  `OMEGA_GATEWAY_HOST_EVENTS_KEY_ID` names. The file must be an absolute path and readable by its
  owner only (mode `0600` or `0400`); a file group or other may access, a bad shape or a short
  secret is refused and nothing is fetched. The file is read again on every attempt, so a
  rotated key is picked up without a restart.
- **Checks.** The declared sha256 must be the sha256 of the manifest's raw bytes as received:
  everything between the `"manifest":` prefix and the body's final closing brace, so EE's
  hand-formatted file (its spacing and trailing newline) is hashed as is. A re-serialisation of
  the parsed JSON is never hashed. The ETag, when sent, must name the same sha256 (exact or weak).
  The manifest then goes through the same strict compiler as before (`manifest.mjs`).
- **Refresh & stale grace.** The first attempt runs before the listeners open; then one every
  `OMEGA_GATEWAY_ROUTE_MANIFEST_REFRESH_MS` (default 30 s, 1 s to 10 min), with `If-None-Match`
  carrying the exact ETag EE gave, so a `304` keeps the loaded manifest. Only `GET` is ever sent
  (EE answers `405` to any other method, `HEAD` included). Each attempt times out after
  `OMEGA_GATEWAY_ROUTE_MANIFEST_TIMEOUT_MS` (default 12 s). During transient transport or
  availability faults (network error, timeout, `502`/`503`/`504`) while a verified manifest is
  already loaded, the gateway retains the last verified manifest in a bounded `stale` grace window
  (`OMEGA_GATEWAY_ROUTE_MANIFEST_MAX_STALE_MS`, default 300 s) with exponential backoff retry and
  cooldown-gated refresh on route miss (`OMEGA_GATEWAY_ROUTE_MANIFEST_MISS_COOLDOWN_MS`, default
  2 s), recovering automatically when EE returns.
- **Transient unavailability vs. authoritative fail-closed.** When closed due to a cold-start
  transient failure or after the stale grace window expires, Console routes receive a distinct
  retryable `503 manifest_temporarily_unavailable` response with a `Retry-After` header (never an
  ordinary `403 route_not_in_manifest`). Every authoritative refusal or integrity/config fault
  closes immediately without serving stale routes and returns `403 route_not_in_manifest`: the
  secrets setting unset or its file refused, no route policy, `404` (EE has no host-event secrets:
  logged as `EE manifest endpoint not configured`), `401` (EE's code `signature_missing`,
  `signature_invalid` or `signature_expired` is logged), any other non-transient status, a sha256
  or ETag mismatch, or a manifest the compiler refuses. The next good attempt reopens the routes
  with a full load.
- **Logs.** Each attempt writes one `omega-gateway.route-manifest` line: `status` (`loaded`,
  `unchanged`, `stale` or `closed`), `reason` when stale or closed, the manifest's `sha256` and
  route count when loaded or stale. No line holds the secret, a signature or the secrets file's
  contents.

**Route policy.** What the gateway decides per route beyond EE's manifest is read from the JSON
file `OMEGA_GATEWAY_ROUTE_POLICY_FILE` names (`src/route-policy.mjs`): `{"schemaVersion":
"omega-gateway-route-policy/v1","about","products","sessionOnly","rateClasses",
"triggerSignature"}`, where `products` is the `omega-route-products/v1` table of the product wall,
`sessionOnly` the `"METHOD /template"` ids only a signed-in person may use, `rateClasses` the ids
that draw on a gateway rate class, and `triggerSignature` the ids that may take trigger
signatures. Self-hosted installs can point `OMEGA_GATEWAY_ROUTE_POLICY_FILE` at the shipped
default policy `services/omega-gateway/config/selfhost-route-policy.json` (which maps each
Omega EE route family explicitly to its product with no catch-all `/workspace` rule) and generate
a `0600` `omega-host-events-secrets/v1` file with `services/omega-gateway/scripts/init-selfhost.sh`
(`init-keys.sh` beside it makes that file, the issuer key pair and the `.env` lines the Compose
overlays need).
Without a valid policy file the gateway loads no manifest and serves no Console route.

The tests use a synthetic manifest and policy with made-up routes (`test/fixtures/`) and a fake
EE that serves them under this contract.

## Channel routes: the conversation's computer

A person's shell in the agent's computer (EE's conversation-computer routes) cannot
spend a one-use key per keystroke, and an `EventSource` cannot attach a header. So the manifest
marks the computer's four terminal stream and input routes `"credential": "channel"`, and their
mint `"credential": "channel-mint"`; every other route, the mint included, keeps one key per
request. `src/channel-token/` holds it all; `server.mjs` only calls it.

- **Mint** (the manifest's `channel-mint` route, a key route): EE answers 201 with a
  `cct_` token bound to the conversation, the person and the computer generation, alive 60 s.
  The gateway passes the answer on unchanged and learns the token from it: by its SHA-256 only,
  with the conversation the mint's path named (it must equal EE's `conversationId`) and the
  verified claims of the key that asked (`bindings.mjs`, `taps.mjs`).
- **A channel request** (`serve.mjs`), before a byte of its body is read: an `Authorization`
  header of any kind is `401 channel_token_invalid` (reason `credential_on_channel_route`; a host
  key is never admitted here and is never spent); exactly one well-formed `token`, no other
  credential in the query; a token this gateway saw minted, still live (`unknown_channel_token`,
  `expired_channel_token`), for the same conversation (`404`, `channel_token_other_scope`). Then
  the role floor, the product wall and the rate limit, judged by the minting key's claims as the
  mint was. EE then gets the request with the token in its query and **no assertion**, and checks
  everything again (EE is authoritative: the person's access, the generation, the terminal).
- **Renewal and refusal follow EE.** An open terminal stream carries EE's `event: channel`
  renewals every 20 s; the gateway reads those short frames as they pass (output events are piped,
  never buffered) and moves its expiry. EE's 401, a 409 `computer_stopped`, or an `event: end` for
  either forgets the token, so the next use is refused here.
- **Never anywhere else.** On any other route `token=` is `400 credential_in_query` (the generic
  rule), and a `Bearer cct_...` is `401 channel_token_invalid` (`channel_token_as_bearer`) before
  anything is sent to the session exchange.
- **Rate class `channel`**: 40/s, burst 120 per user and workspace (a shell sends about one request
  per keystroke; `write`'s 5/s would cut it). On a Redis outage it falls back to this replica's
  buckets like `read`, so an open shell keeps working. One token's requests reach only the replica
  that carried its mint, but a person with terminals open in conversations pinned to N replicas
  gets up to N times the budget for the outage (at most one replica per conversation whose
  computer they run). The manifest compilers allow the class on channel routes only.
- **Bounded memory.** At most 8 bindings per person and computer (EE's own bound: a ninth mint
  retires the oldest at EE and here alike) and 50,000 in all, so one person minting at the mint's
  rate cannot push other people's bindings out.
- **One replica's memory (decided).** A channel request must reach the replica that carried its
  mint, sticky on the conversation id, which EE's own single-replica token store already requires.
  A miss is refused 401 and the client mints again; it is never forwarded on trust. A gateway
  restart forgets every token the same way.
- **Logs.** No line holds a token: the access line has the route template, the refusal line the
  path without its query, and both sinks also replace any `cct_` value or `...token=` pair
  (`redact.mjs`; EE's access sink does the same).
- **Hosted launch gate: the front of the gateway.** The token travels in the URL, so anything in
  front of the gateway that writes query strings to its access log would record it. Before a
  hosted launch, the load balancer or ingress for `/omega/api/**` (at least every `channel`
  route of EE's manifest) must log no query string, checked on the hosted stack by sending a
  well-formed unknown `cct_` value and finding it in no log. This repository holds no hosted
  ingress for the gateway, so it is not checked here.

## Console-origin listener

Set `OMEGA_CONSOLE_ORIGIN` to run a second listener (`OMEGA_CONSOLE_PORT`, default 8081) for the
Console's own origin, same site as Future AGI but a different origin. It serves the Console build
(`OMEGA_CONSOLE_STATIC_DIR`) with `Content-Security-Policy: default-src 'self'; script-src 'self'
https://js.stripe.com; … frame-ancestors <Future AGI origin>` and the other security headers. One file of the build,
`sealed-page.html`, has a policy of its own: the Console frames it to show a web page an agent
made. Styles inside that page apply, nothing is loaded from or sent to any address, and only the
Console inside Future AGI may frame it. The listener also serves the same API under the
base path, which here **accepts pre-minted assertions only**: a Future AGI browser token is
`401 omega_assertion_required` and never reaches the issuer from this origin. Trusted Types are
report-only until `OMEGA_CONSOLE_TRUSTED_TYPES=enforce`. CSP reports go to
`/omega/console/__omega/csp-report` (with `/__omega/csp-report` still accepted for
backwards compatibility) and are logged as directive and blocked origin only.

## Observability

One JSON access line per request on stdout: request id, route template (never the raw path),
status, durations (`mintMs`, `eeMs`), rate class and store, refusal reason, and the org and
workspace as hashes. Never bodies, tokens, headers or query strings. With
`OMEGA_GATEWAY_OTLP_TRACES_URL` set, the same request becomes an OTLP span sent to a Future AGI
Observe project (`OMEGA_GATEWAY_OTLP_PROJECT`, default `omega-console-ops`), with the key pair
read from `OMEGA_GATEWAY_OTLP_CREDENTIALS_FILE` (`{"apiKey","secretKey"}`). A 5xx is an error
span. Export is batched and bounded and never blocks a request.

## Requests the HTTP parser refuses

Node's parser stays strict (no `insecureHTTPParser`). A request it refuses never reaches the
routes, so it has no access line: a control byte in a header value or cookie, a method it does not
know, `Transfer-Encoding` with `Content-Length`, headers over 32 KiB. Each gets a JSON answer,
`{"error":"bad_request"|"request_headers_too_large"|…,"reason":"hpe_…"}` (400, 431, 413 or 408;
`reason` is the parser's code), `Connection: close`, and one `omega_gateway_refused` line on
stderr with `method` and `path` `-`, never the refused bytes; a client that went away (closed
mid-request, or a connection never used until the request timeout) gets no line. Before OME-609
Node answered these with an empty 400, 408, 413 or 431, which an ingress in front relays with its
own `Server: nginx`: the "empty nginx 400s on /omega/api". Their mark in an ingress log is `upstream_status` 400 or 431
with no access line from the gateway. The 32 KiB header limit (Node's default is 16 KiB) is
ingress-nginx's default `large_client_header_buffers 4 8k`, so IAP's cookies and assertion,
spread over several header lines, are refused by the ingress first or not at all.

## Shutdown

`SIGTERM`: stop accepting, end open event streams at once with a clean end (clients reconnect
with `Last-Event-ID` to another replica), give other in-flight requests up to
`OMEGA_GATEWAY_DRAIN_MS` (10 s), flush spans, exit 0.

## Session exchange (Django)

`POST /accounts/omega/session-exchange/` (`futureagi/accounts/views/omega_session.py`) takes an
opaque FutureAGI browser access token in `Authorization: Bearer …` and the body
`{"audience":"omega-squad", "count"?: 1-8}`, and returns
`{"accessToken":"omega_delegate_<RS256 JWS>","tokenType":"Bearer","expiresIn":45}`, plus
`accessTokens` (every key, the first being `accessToken`) when `count` is sent, with
`Cache-Control: no-store`.

- Claims: `iss`, `aud`, `sub` (host user UUID), `org_id`, `workspace_id`, `role`, `iat`,
  `exp = iat + 45`, and fresh random `jti` and `nonce` per key that EE consumes once.
- Roles: organization owner (15) maps to `owner`, admin (8) to `admin`, member (3) with a
  workspace member/admin grant to `member` (a workspace admin is never promoted). Viewers are
  refused with `403`, code `omega_viewer_not_admitted`.
- Limited to 120 calls a minute per user (`accounts/omega_throttles.py`, Django's cache), 429
  with `Retry-After`. The observe-target lookup is limited to 60 a minute per API key, counted
  before the secret is compared, and the secret is compared in constant time after a lookup by
  the key's public id.
- Any browser session Future AGI itself still accepts is accepted, however the person signed in
  (password, passkey, social, SAML) and however long ago. `auth_time` is present only when Future
  AGI checked a credential itself, and may be old. A check dated in the future is left out.
- Refused: cookies alone, refresh/revoked/expired tokens, sessions support started (`403`, code
  `support_session`), password reset links, inactive users, and
  `X-Organization-Id`/`X-Workspace-Id` selections that differ from the resolved context.
- Off (503) unless `OMEGA_SQUAD_DELEGATION_ISSUER` (https), `OMEGA_SQUAD_DELEGATION_KEY_ID`
  and `OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE` (absolute path to a regular RSA-2048+ PEM
  owned by the backend user, mode 0400/0600, no symlink) are all set.
- EE trusts the issuer through a public-only JWKS with the matching `kid`; the same JWKS is
  given to this gateway as `OMEGA_ASSERTION_JWKS_FILE`.

## Modes

|                                      | `cloud` (default)                    | `local` (`OMEGA_GATEWAY_MODE=local`)  |
| ------------------------------------ | ------------------------------------ | ------------------------------------- |
| EE, issuer, collector URLs           | HTTPS, not loopback                  | loopback only (http or https)         |
| Browser and Console origins          | HTTPS, not loopback                  | loopback only                         |
| `OMEGA_ASSERTION_JWKS_FILE`          | required                             | optional                              |
| `OMEGA_GATEWAY_RATE_LIMIT_REDIS_URL` | required (`redis://` or `rediss://`) | optional (loopback); else per process |
| Listener                             | `HOST` or `0.0.0.0`                  | `127.0.0.1`                           |

`config/local.env.example` is the loopback template. It contains no credential.
Without `OMEGA_ASSERTION_JWKS_FILE` the gateway starts in local mode and its probes pass, but
the product wall refuses every signed-in request `503 verification_unavailable`
(`product-wall.mjs`): set it in local mode too whenever you call real routes.

## Checks

```sh
node --test services/omega-gateway/test/*.test.mjs
# with a real Redis (two-replica limits):
OMEGA_GATEWAY_TEST_REDIS_URL=redis://127.0.0.1:6379 \
  node --test services/omega-gateway/test/*.test.mjs
```

The tests never read EE's route list: they use the synthetic manifest and route policy in
`test/fixtures/` (made-up routes only), served by a fake EE under the manifest endpoint's
contract (`test/runtime-manifest.test.mjs`).

`futureagi/accounts/tests/test_omega_gateway_bridge.py` runs the real Django exchange, this
gateway as a subprocess and a stub EE, and proves what EE receives.

## Provenance

Ported from Squad `services/omega-squad-gateway`, then rebuilt
here: the hand-written route lists were replaced by the manifest compiler,
and the request path was split into the modules above. `test/policy.test.mjs` keeps Squad's
config assertions; route assertions live in `test/wall.test.mjs` and
`test/customer-routes.test.mjs`, and `test/forward-target.test.mjs` proves on real sockets that
what the gateway matched is what EE receives.
