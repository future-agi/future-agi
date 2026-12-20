# Gateway blast radius: what each credential and component exposes, and how to revoke it

For each part of the gateway stack, this page explains what an attacker who
holds a credential or component can read, spend, or call, how to revoke it, and
how long revocation takes to reach every gateway replica on the `dev` branch.

The scripted part of the drill is
`agentcc-gateway/scripts/release/blast-radius-drill.sh` (see [The
drill](#the-drill)). Supply-chain controls are in
[supply-chain.md](supply-chain.md).

## How changes reach the replicas

Three paths carry a change to the gateway. Every component below uses one of them.

| Path                               | What it carries                                                                                                                                                   | Reaches                                                                                                                                                                                                      |
| ---------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Redis pub/sub `agentcc:key:revoke` | A virtual key revoked through `DELETE /-/keys/{id}` (`agentcc-gateway/internal/server/admin_keys.go`, `agentcc-gateway/internal/redisstate/revocation.go`)        | The replica that handled the call immediately; every other replica on the same Redis as soon as it reads the pub/sub message (53 to 118 ms in local two-replica drill runs, polled every 20 ms).             |
| Push from Django                   | Org config, including provider credentials, managed opt-in, privacy, and policy (`futureagi/agentcc/services/config_push.py`)                                     | One replica: Django calls `AGENTCC_GATEWAY_INTERNAL_URL` (`futureagi/agentcc/services/gateway_client.py`), which a load balancer routes to one replica.                                                      |
| Control-plane sync                 | Every org config and every active key, pulled from Django (`agentcc-gateway/internal/tenant/startup_sync.go`, `agentcc-gateway/internal/tenant/spend_sync.go`)    | Every replica, once per `control_plane.sync_interval`: 60 s in `docker-compose.yml` and Helm (`AGENTCC_SYNC_INTERVAL`), and disabled at the gateway's standalone default of 0.                               |

So an org config change, such as a removed provider key, takes effect at once
on one replica and within one sync interval on the rest. With a control-plane
URL, `sync_interval` is bounded to `(0, 60 s]`; zero, negative, and larger
values are clamped to 60 s with a startup warning. Managed credit balances live
in shared Redis, so balance updates reach every replica at once.

A revocation holds through a key sync that read the key list before it: the
sync keeps a revoked key revoked (`agentcc-gateway/internal/auth/keystore.go`,
`SyncFromHashes`, `TestSyncFromHashes_KeepsARevokedKeyRevoked`). A replica on
another Redis, or with none, gets no pub/sub revoke message and drops the key
at its first control-plane sync after Django stores the key as revoked. A key
created on that replica stays until a sync that starts at least
`control_plane.key_sync_grace` (30 s by default) after key creation
(`agentcc-gateway/internal/auth/keystore.go`, `syncFromList`).

## Components and credentials

### Gateway admin token (`admin.token`, `AGENTCC_ADMIN_TOKEN`)

One shared secret checked by both Django and the gateway
(`agentcc-gateway/internal/config/config.go`).

- **Read.** Every org's config through Django's `GET /agentcc/org-configs/bulk/`
  (`futureagi/agentcc/views/org_config_bulk.py`, `IsAdminToken`). That payload
  is the push payload (`_build_payload`), so it holds every org's provider
  credentials, managed upstream keys, and MCP secrets in clear. It can also read
  every active key's hash (`/agentcc/api-keys/bulk/`) and the gateway's
  `/-/config`.
- **Spend and call.** Every `/-/` admin route on every replica: create keys
  for any org (`/-/keys`), replace any org's config (`/-/orgs/{id}/config`),
  and grant managed credits (`/-/orgs/{id}/credits/granted`). With the
  credentials returned by the bulk endpoint, it can also call every upstream
  directly outside the gateway.
- **Revoke.** Set a new token in Django and on every gateway, then restart
  every replica. `POST /-/reload` is not enough: it switches `/-/config` and
  other `checkAdminAuth` routes to the new token, but `/-/keys`, `/-/orgs`,
  rotation, and cluster routes keep the token read at startup
  (`agentcc-gateway/internal/server/server.go`). Then rotate every credential
  the bulk endpoint could return.
- **Reaches every replica.** When the last replica has restarted.

### Data-plane process (the gateway binary)

- **Read.** Its memory holds the admin token, the webhook secret, the MCP
  state keys, and the config of every org it has loaded, with their provider
  credentials and managed upstream keys. Virtual keys from the control plane
  reach it only as SHA-256 hashes (`agentcc-gateway/internal/auth/keystore.go`);
  static keys written into its YAML config (`auth.keys`) are in that file and in
  memory in clear.
- **Spend and call.** Everything the admin token can, plus every upstream with
  any loaded credential.
- **Revoke.** Redeploy from an image whose signature you checked
  ([supply-chain.md](supply-chain.md#checking-a-release-yourself)). Then rotate
  the admin token (above), rotate any managed upstream provider keys at the
  upstream provider and update/re-push affected org configurations, and rotate
  the webhook secret and `AGENTCC_MCP_STATE_KEYS`. Each customer must also
  rotate the provider keys they supplied to the gateway at their provider.
- **Reaches every replica.** New credentials reach the replica Django pushes
  to at once, and the others within one sync interval. The admin token and
  MCP state keys take a restart of every replica.

### Redis

The gateway keeps no provider credential and no raw virtual key in Redis
(`agentcc-gateway/internal/redisstate/`,
`agentcc-gateway/internal/cache/backend_redis.go`, and the rate-limit, quota,
credits, and budget plugins).

- **Read.** Managed credit state per org (`mc:{<org>}`), the settlement
  outbox, rate-limit and budget counters (`agentcc:rl:`, `agentcc:budget:`),
  per-key credits (`agentcc:credits:`), license runtime state
  (`license_grant:`, `license_session:` and related keys), agent routing
  signals, and cached responses when the response cache uses the Redis backend.
  Cached responses are request content.
- **Spend.** It can raise an org's managed balance in Redis so the org spends
  past what it paid, or delete outbox entries so settled spend never reaches the
  ledger. The ledger in Django remains the system of record; compare the ledger
  with Redis manually and re-push granted balances from the ledger to restore
  balance state.
- **Call.** Publishing on `agentcc:key:revoke` revokes any key id on every
  replica, which is a denial of service. The channel ignores `redis.prefix`,
  and Redis pub/sub ignores the database number, so every gateway on that
  Redis server hears it.
- **Revoke.** Change the Redis password or ACL, put it in every gateway's
  config, restart every replica, then re-push granted balances from the ledger.
- **Reaches every replica.** When the last replica has restarted.

### Django (the control plane)

- **Read.** Everything: provider credentials (Fernet-encrypted, with the key
  in its environment), managed upstream keys, the admin token, users, request
  logs, and the managed credit ledger.
- **Spend and call.** Grant credits through the ledger, push any org config
  to the gateways, and call the gateway admin API with the admin token.
- **Revoke.** Rotate the admin token, the Fernet key, every provider
  credential, every `OrgApiKey`, and every session. Reconcile the ledger against
  a known-good backup.
- **Reaches every replica.** Pushed config: one replica at once, the rest
  within one sync interval. The admin token: when the last replica has
  restarted.

### Browser console

The console calls Django as the signed-in user, so a stolen session or an XSS
in the console has that user's role. For an Owner or Admin that is the next
section. Secrets saved in the console never come back in clear: provider
credentials are returned masked
(`futureagi/agentcc/serializers/provider_credential.py`), and managed upstream
keys and MCP secrets are write-only.

- **Revoke.** Log out, or reset the password. Logout deactivates the session
  token and deletes its cache entry (`futureagi/accounts/views/signup.py`), and
  a password reset does the same for every session of the user, so both act at
  once. A session token is cached for 2 days, renewed on each use
  (`AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES`). The cached path does not reread
  the token's `is_active` (`futureagi/accounts/authentication.py`), so any path
  that deactivates a token without deleting its cache entry does not end the
  session immediately.
- **Reaches every replica.** The gateway never sees console sessions.

### Org admin key (an Owner or Admin)

An org's `OrgApiKey` (`X-Api-Key` and `X-Secret-Key`; the `system` key acts as
the org's first user, `futureagi/accounts/authentication.py`), or an Owner's or
Admin's console session.

- **Read.** The org's request logs, under the org's configured content mode,
  and its config. Not its stored provider credentials, which come back masked.
- **Spend and call.** Create virtual keys, and so spend through them. Change
  what the gateway spends, routes, or enforces for the org: managed opt-in,
  budgets, provider credentials, routing, privacy, guardrails, and MCP servers
  (`IsOrgGatewayAdmin` in `futureagi/agentcc/permissions.py`). It cannot grant
  managed credits or call the gateway's admin routes.
- **Revoke.** Disable or delete the `OrgApiKey`, or remove the user's Owner or
  Admin role. Both are read from the database on every request, so they act at
  once. Keys it created stay valid: revoke them as virtual keys (next section),
  and review config changes in the org-config version history
  ([restore an earlier one](../guardrails.md#restore-an-earlier-guardrail-setting)).
- **Reaches every replica.** The gateway never sees this credential. Config
  it pushed stays until a new version is pushed (one replica at once, the rest
  within one sync interval).

### Virtual key

- **Read.** Its own calls' responses, and its own org's stored files, stored
  Responses, and async jobs. Each of these belongs to the org of the key that
  KeyAuth authenticated when it was created (`callerOrgID` in
  `agentcc-gateway/internal/server/handlers.go`). Another org's key, or a key
  with no org, cannot list them, and gets the same 404 as for a missing object
  when it reads, downloads, or deletes one
  (`agentcc-gateway/internal/server/stored_objects_org_scope_test.go`). An org
  key cannot queue an async job: it gets 400 `deferred_run_unavailable`. The
  response cache is partitioned the same way: every exact and semantic cache
  key, and every vector-store filter, starts from the org of the authenticated
  key, so a key is never served a response cached under another org or under
  the no-org tenant
  (`agentcc-gateway/internal/server/cache_org_scope_test.go`,
  `agentcc-gateway/internal/plugins/cache/org_scope_test.go`).
- **Spend and call.** Every model and provider its ACL allows, as its org. Its
  org is server-owned key metadata, which the caller cannot change
  (`agentcc-gateway/internal/auth/keystore.go`). It spends the org's own
  provider keys (billed to the customer by the provider) and, if the org opted
  in, the org's managed credits, within the key's own limits. It is not an
  admin credential: the drill checks that it gets 401 on `/-/keys`.
- **Revoke.** Revoke or delete it in the console. Django calls
  `DELETE /-/keys/{id}` on one replica
  (`futureagi/agentcc/services/auth_bridge.py`). If that call fails, Django
  marks the key revoked and the next sync revokes it on the gateway.
- **Reaches every replica.** At once on the replica that took the call, then
  through Redis pub/sub to the others (53 to 118 ms in local drill runs). If
  Redis is down at that moment, the others keep the key until their next
  control-plane sync (at most a 60 s interval in control-plane mode). Negative
  `retired` entries are applied even when no active key remains. A complete
  snapshot with `issued_ever > 0` is authoritative even when empty; unlisted
  keys made through the admin API then expire out of the short create/sync
  grace window. Older responses without a snapshot, incomplete snapshots, and a
  database reporting `issued_ever = 0` retain the non-destructive empty-list
  guard.

Gateway keys are person-owned, require live organization membership at sync,
and do not claim role-derived scopes. A config seed in control-plane mode must
be `internal`, with neither `org_id` nor `user_id`; it returns retriable 503
`key_list_not_loaded` until the first seed-conflict answer. A hash that collides
with any stored personal key (including deleted/revoked rows) is refused on
every restart. Both sides of a config/synced hash collision are dropped.
Standalone gateways retain their operator-owned static config credentials;
they have no control-plane org/person model.

### Runtime token

The gateway does not currently accept managed runtime tokens on `dev`:
`runtimeTokenMiddleware` and `runtimeIdentity` in
`agentcc-gateway/internal/server/hook_runtime_identity.go` are no-op stubs
(`runtimeTokenMiddleware` returns `next` unchanged and `runtimeIdentity` only
records `observeHook`). No request can authenticate with a runtime token until
runtime-token verification is implemented.

## The drill

The drill is a checklist: the script runs the items the local stack can run,
and prints the rest for a person to do.

```bash
SCN_REDIS=127.0.0.1:16379 SCN_REDIS_DB=<your db> \
  bash agentcc-gateway/scripts/release/blast-radius-drill.sh
```

It builds the gateway and the mock upstream, starts two gateway replicas on
one Redis, and checks:

1. A key pushed the way Django pushes it (`POST /-/keys/sync`) works on both
   replicas.
2. A virtual key gets 401 on an admin route, and so does a wrong admin token.
3. Revoked on replica A (`DELETE /-/keys/{id}`), the key gets 401 on A at once
   and on B within `DRILL_MAX_MS` (2000 ms by default). It prints the measured
   time, and checks that another key still works on B.

It prints these as manual items, which no script checks:

- Revoke a key with Redis stopped, and confirm the other replicas drop it at
  their next sync.
- Rotate the admin token by restarting every replica.
- Rotate the Django secrets: the admin token, the Fernet key, and provider
  credentials.
- End a console session by logout or password reset.
