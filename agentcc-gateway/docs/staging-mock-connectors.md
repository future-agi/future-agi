# Staging mock connectors

Two connector apps exist only so that a staging environment has something a person can connect, use, fail and disconnect without reaching a real vendor:

| App id | Name | Sign-in | Endpoint |
| --- | --- | --- | --- |
| `staging-mock-key` | Mock key app (staging) | API key, sent as `Authorization: Bearer <key>` | `<base>/mcp-key` |
| `staging-mock-oauth` | Mock sign-in app (staging) | MCP OAuth with dynamic client registration; a consent page with Approve and Deny | `<base>/mcp` |

The test key of the key app is the mock's fixed synthetic bearer, `e2e-mcp-upstream-bearer-not-a-secret` (it guards nothing); any other key is refused 401, and the console says the app did not accept the key. Both apps have lifecycle status `test`. They are never in the repository's catalog, the embedded bundle or Django's committed bundle: they are built at deploy time.

This page is deploy notes. It does not set the flag below, and no file under `deploy/` may name it (a test, `TestNoDeployFileNamesTheTestConnectorsFlag` in `internal/config`, fails if one does).

## The flag

`AGENTCC_ALLOW_TEST_CONNECTORS=1` admits test-only apps. Only the value `1` admits them. It is read from the environment (`internal/config/test_connectors.go` in the gateway, `os.environ` in `agentcc/services/connector_catalog.py` for Django), never from YAML, an organization's settings or a request.

| Component | Staging catalog mounted | Flag unset (or not `1`) |
| --- | --- | --- |
| Gateway (`connectors.catalog_dir`) | loads it | refuses at start-up: `connectors.catalog_dir <dir> holds test-only records (app staging-mock-key, ...): they are admitted only on a staging gateway that sets AGENTCC_ALLOW_TEST_CONNECTORS=1`. The gateway does not start. |
| Django | lists both apps | hides both apps and refuses an add of either as not found; a saved server that names one has no catalog record |
| Embedded catalog | not applicable (the embedded bundle never holds a test-only record, with or without the flag; a Go test and `agentcc-catalog check` guard that) | same |
| `agentcc-connectors` (REST runtime) | reads the same directory with the same rule | refuses it the same way |

Set the flag on the staging gateway, Django and (if it is given the staging catalog directory) the connectors runtime only. Production never sets it, and without a catalog directory containing test-only apps it has no effect.

## What the deploy builds and mounts

```
MOCK_BASE_URL=https://<staging-host>/_mock-connectors \
OUT_DIR=<dir> \
  scripts/connector-catalog/build-staging-mock.sh
```

- `<OUT_DIR>/catalog/` is a gateway catalog directory: every real app plus the two mock apps. Set `connectors.catalog_dir` to it.
- `<OUT_DIR>/django/catalog.json` is the matching bundle. Mount it at `/app/backend/agentcc/connector_catalog/catalog.json` in the Django container (`futureagi/agentcc/connector_catalog/catalog.json` in a checkout; the path is fixed in `BUNDLE_PATH`).
- The build runs in a fresh directory inside `OUT_DIR` and replaces `catalog/`, `django/` and `build.log` only when it has succeeded; `OUT_DIR` is refused when it is, holds or sits inside the repository's catalog or the templates. The inputs and outputs are in the script's header. `MOCK_BASE_URL` is `https`, a lowercase host with a dot, and a path of its own, no query. The host is the staging host: no new hostname, DNS record or certificate.

## The service: `connector-mock`

The image is `e2e/stack/mcp-mock/Dockerfile` (the mock's e2e image, which is also the staging service); build it from the repository root with the Dockerfile's usual context. Its throwaway TLS material is unused in staging mode (`--build-arg MOCK_TLS_HOST=<host>` names another host in it).

| | |
| --- | --- |
| Switch | `MCPMOCK_PUBLIC_BASE=https://<staging-host>/_mock-connectors` (the same value as `MOCK_BASE_URL`); unset, the image is the e2e mock |
| Listen | `MCPMOCK_LISTEN`, default `:8080`; plain HTTP, TLS ends at the ingress |
| Redirects | `MCPMOCK_REDIRECT_ORIGINS`, comma-separated `https://host[:port]` origins a client may register redirects on; unset, only the origin of `MCPMOCK_PUBLIC_BASE`. Set it to the API host when the product's sign-in callback (`/agentcc/mcp/connect/callback/`) is on another host than the ingress serving the mock. Any other redirect is refused `invalid_redirect_uri`, so the mock is no open redirector on the shared host |
| Health | `GET /_mock-connectors/healthz` answers 200 |
| State | in memory; a restart forgets registered clients, codes and tokens |
| Journal | none: the request and charge journals are not kept in staging mode |

It serves only these paths; everything else is 404, and there is no control API and no journal of received requests:

- `/_mock-connectors/*`: `/healthz`, `/mcp-key`, `/mcp`, `/authorize`, `/token`, `/register`, `/revoke`, `/.well-known/openid-configuration`, `/.well-known/oauth-authorization-server`, `/.well-known/oauth-protected-resource` and `/.well-known/oauth-protected-resource/mcp`.
- `/.well-known/oauth-protected-resource/_mock-connectors` and `/.well-known/oauth-protected-resource/_mock-connectors/mcp` (RFC 9728 path insertion at the host root).
- `/.well-known/oauth-authorization-server/_mock-connectors` (RFC 8414 path insertion at the host root).

The ingress must send exactly those to the service, the request URI unchanged. Django's discovery (`agentcc/services/mcp_upstream_oauth.py`, `_protected_resource` and `_authorization_server`) reads the path-inserted URLs at the host root, so the two root-level paths above are required for the sign-in app, not only the `/_mock-connectors` prefix. The OpenID document under the base is the third place it tries for the issuer.

Every URL the mock publishes (issuer, endpoints, resource, the 401's `resource_metadata`, the consent form's action) names `MCPMOCK_PUBLIC_BASE`.

## Known limits

- The mock's authorization server accepts any dynamic registration and keeps clients in memory without a cap, and its consent page has no login: it is a test server on a public path of staging. Keep it out of any environment with real data.
- The consent page is the mock's own, plain; the console's own pages around it (the registration confirm, the callback page) are the product's.
- After a restart of the mock, an organization that registered before it holds a client id the new mock does not know. Django reuses the client it registered for that issuer, so a new sign-in is refused until that registration is forgotten (`forget_upstream_client` in `agentcc/services/mcp_upstream_oauth.py`); this was not exercised in the walk.
- Turning the flag off after the mock apps were connected: a server already saved from one stays in the organization's config but stops working. Django hides it from the connection and shared-sign-in lists and leaves it (and any virtual server made only of it) out of every config push (`connector_catalog.is_test_only_ref`, `config_push._without_test_only_servers`); a gateway whose loaded catalog lacks its catalog record does not build it, so no call reaches the mock (the call answers `virtual server not found`). The gateway skips it rather than reporting a load error, because a load error would hold the organization's whole pool at its last known good. The gateway rule is "a saved `catalog_ref` that is not in the loaded catalog is not served", with the flag not 1; it also applies to a real app removed from a catalog directory. With the flag at 1 nothing changes.
