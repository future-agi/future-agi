# MCP on the gateway

The gateway serves the Model Context Protocol at one endpoint, `/mcp`. An
agent connects to it with a gateway API key and gets the tools of the MCP
servers its organization has added. The gateway connects to each upstream
server with the organization's own credential, applies the key's tool
filters, and records every tool call.

This page covers connecting an agent, which servers a key reaches, what the
first tool listing trusts, and the settings a self-hosted gateway needs,
including the deployment gates the Console names.

## Connect an agent

Point any MCP client at the gateway's `/mcp` with a key of your
organization, sent as `Authorization: Bearer <key>` or `x-api-key: <key>`:

```json
{
  "mcpServers": {
    "futureagi": {
      "url": "https://gateway.example.com/mcp",
      "headers": { "Authorization": "Bearer <your gateway key>" }
    }
  }
}
```

- `tools/list` returns the tools of your organization's servers, each named
  `<server>__<tool>` (for a server with id `github`, its `search_issues`
  tool is `github__search_issues`).
- A key's `allowed_tools` and `denied_tools` narrow what it can list and
  call.
- With request auth on (`auth.enabled`), every method and path under
  `/mcp` needs a valid key. With request auth off, a request with no key
  is served the gateway's config-file servers while `mcp.static.org_id` is
  unset, as before; it gets 401 on a virtual server and once
  `mcp.static.org_id` is set. A key that is sent is checked either way. A
  session belongs to the key that opened it, and any other key gets 404
  for it.
- One endpoint serves clients of MCP versions 2026-07-28 and 2025-06-18.

## Which servers a key reaches

| Key                                                                                      | Servers it reaches on `/mcp`                                                                                                          |
| ---------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| A key of an organization                                                                 | That organization's servers, and no other organization's                                                                              |
| A key with no organization (such as a key in the gateway's config file with no `org_id`) | The servers in the gateway's config file (`mcp.servers`)                                                                              |
| A key of the organization named by `mcp.static.org_id`                                   | Its organization's servers and the config file's servers; a server the organization saved shadows a config-file server of the same id |

When `mcp.static.org_id` is set, a key with no organization reaches no
config-file server.

An organization's servers are served while MCP is on for that
organization (`mcp.enabled` in its config, which an Owner or Admin turns
on in Connectors & MCP). A server saved with `enabled: false` is not
connected.

Two organizations can each add a server with the same id, such as
`github`, pointing at different accounts. Each organization's keys list
and call only their own, and each call reaches only the caller's
organization's upstream.

## What the first listing trusts

By default, the gateway trusts the first list of tools from a server with no
pins. The tools do not wait for admin review: the next revision sync, which
runs every minute, records the definitions listed then as the baseline. If the server is already
compromised when you add it, its definitions are trusted before anyone reviews
them. Once the baseline is pinned, the default policy holds any new tool or
changed definition (such as a changed description or schema) for an Owner or
Admin to review.

In **Connectors & MCP > Security & approvals > Tool trust**, look under
**Accepted pins** to see which revision is pinned for each tool.
**Reviewed definitions** shows accepted definitions when available. Under
**Pending review**, compare a proposed definition and approve or reject it.

To review first listings from unpinned servers too, set
`mcp.pinning.auto_baseline` to `false` in the organization's gateway config
(`POST /agentcc/gateways/{id}/update-config/`) before adding the server. Leave
`mode` and `new_tools` at `quarantine` so tools without pins wait for approval.
This does not affect tools already pinned by a connector catalogue add. On the
review screen, choosing **Unpin** and confirming **Remove pin** for a server's
last pin also turns off automatic baselines for the whole organization.

<!-- Maintainer references:
Defaults: agentcc-gateway/internal/tenant/config_mcp.go:560-562.
Quarantine fallback and first-listing policy: agentcc-gateway/internal/mcp/pin/pin.go:41,89-98.
Last-pin check, config update and warning: frontend/src/sections/gateway/mcp/trust/RevisionReview.jsx:112-120,165,215-216.
Request-body tests: frontend/src/sections/gateway/mcp/trust/RevisionReview.lastPinBaseline.test.jsx.
-->

## Run it on your own gateway

This setup is for a **self-hosted gateway operator**. The hosted profile
requires MCP to remain off; saved organization settings cannot change that
runtime policy.

1. **Keep existing state keys.** If the deployment already has state keys,
   retain and reuse them. For a fresh deployment with no keys, generate **one
   current key once** in a private operator terminal:

   ```sh
   openssl rand -hex 32
   ```

   This produces 64 ASCII hexadecimal characters from 32 random bytes
   (256 bits of entropy). Use the complete output line, without its trailing
   newline, as one raw-text key. Each key must contain at least 32 bytes of
   input material. The gateway derives purpose-specific AES keys with HKDF
   from those text bytes; it does not hex- or base64-decode the input or
   require a Fernet key format. The 64-character output is valid raw input,
   not a requirement to provide a decoded 32-byte key.

2. **Store and supply the key securely.** Save it in your deployment's secure
   secret storage and provide it to the gateway process as
   `AGENTCC_MCP_STATE_KEYS` through your deployment's secret-injection
   mechanism. Start fresh with one current key and persist it across gateway
   restarts; do not generate a replacement on every startup. Do not put key
   values in the browser, source control, logs or support tickets.
   Alternatively, `mcp.state_keys` is a YAML list of raw-text key strings in
   protected gateway configuration. A non-empty `AGENTCC_MCP_STATE_KEYS`
   replaces that list: it is comma-separated, current key first, with
   surrounding whitespace and empty entries removed.
3. **Enable the self-hosted runtime and restart the gateway.** Set
   mcp.enabled: true in the gateway runtime configuration shown below,
   including if it was explicitly false, and restart the gateway with the
   persisted keys available. Saving organization settings alone does not
   apply this runtime change. In the production Helm chart, set
   agentccConnectors.enabled: true; Helm generates and persists
   AGENTCC_MCP_STATE_KEYS, enables the in-cluster /mcp wiring, and passes
   the gateway MCP feature flags. If secrets.existingSecret is used, add
   AGENTCC_MCP_STATE_KEYS to that Secret.

4. **Enable the organization separately if needed.** Once the gateway serves
   MCP, an Owner or Admin can use **Turn on MCP** if the organization is off.
   That action changes the organization's saved MCP switch; it neither
   provisions state keys nor enables a deployment whose runtime is off.

**Intentional key rotation:** generate a new current key once and put it
first in the comma-separated `AGENTCC_MCP_STATE_KEYS` list, followed by the
existing keys needed for previously sealed state. The gateway seals new
state with the first key and tries all listed keys when opening state.
Retain prior keys while previously sealed state is still needed; removing
them can make that state unreadable. Keep both persistent state and its
securely stored keys when restarting or re-enabling MCP.

```yaml
mcp:
  enabled: true
  # Required with MCP on: AGENTCC_MCP_STATE_KEYS (comma-separated),
  # or mcp.state_keys (a YAML list); current key first,
  # each at least 32 bytes of raw-text input material.
  static:
    org_id: "" # an organization that also gets the servers below
  servers:
    search:
      transport: "http"
      url: "https://mcp.example.com"
      auth:
        type: "bearer"
        token: "${MCP_SEARCH_TOKEN}"
  egress:
    private_allow:
      - "10.0.0.0/8" # only for upstreams on your own network
  # fair_use: # limits on tool calls; 0 or unset is no limit
  #   org_rpm: 600
  #   key_rpm: 300
  #   max_concurrent: 32
```

- **Organizations' servers** come from the platform: with a control plane
  set (`control_plane.url`), the gateway serves each organization the
  servers in the config the platform pushes for it.
- **Fair use limits.** `mcp.fair_use` limits the tool calls of every
  organization on the gateway: `org_rpm` is an organization's calls a minute,
  `key_rpm` one key's calls a minute, and `max_concurrent` an organization's
  calls running at once. Each is off at `0`, the default. A call over a limit
  is refused with `tool_rate_limited` before it reaches the tool server. The
  limits an organization sets on its own virtual servers apply as well, so it can
  lower these limits and never raise them.
  - Only a call that is sent to a tool server counts, here and for the calls a
    minute of a virtual server. One that a limit, the Run guard, a budget or a
    guardrail refuses counts until then and gives its minute back, unless that
    minute has ended. A call takes its place among the
    running ones after the Run guard and the budgets, and holds it while the
    guardrails check its arguments.
  - All workspaces of an organization share `org_rpm` and `max_concurrent`.
  - They hold for tool calls over MCP and for calls through
    `/v1/connectors/{serverId}/proxy`, which share the counts. On that route a call
    over a limit gets 429 with the code `tool_rate_limited` and a `Retry-After`.
    Tool tests in the platform have the same limits with counts of their own.
  - Keys without an organization share the limits of one.
  - With Redis the minute slides: the calls of the last 60 seconds count, weighted,
    so room comes back little by little. Without Redis each minute starts fresh, so
    up to twice the limit can come within 60 seconds where one ends and the next
    begins.
  - With Redis the replicas share the counters. Without Redis each replica counts
    for itself, so set `mcp.ratelimit.replicas` to how many run and each applies
    its share, at least 1; a refusal then names the share. While Redis does not
    answer, most calls are refused, because their key cannot be checked; what does
    get through counts on its replica, with the whole limit. A call that ends in
    that time can hold its place for about half a minute longer.
  - `POST /-/reload` applies changed limits, except on a hosted gateway, which
    needs a restart.
- **How long a tool call may take.** `timeout_ms` of a server bounds each of its calls.
  Without it, `mcp.tool_call_timeout` counts for a server of the configuration file, and
  30 seconds for a server of an organization.
  - When neither is set, a call may go on after 30 seconds, up to 290, so that a tool can
    make a report. Each such call holds a place of `server.max_in_flight`, so only a
    quarter of these places are for them, and a 32nd for one organization: 16 of the
    default 512, 32 of 1,024. With `server.max_in_flight_per_org` set, it is at most a
    quarter of that. Each replica counts for itself.
  - A call that finds no place ends at 30 seconds. The answer says how long the gateway
    waited, that the tool's work may still be going on, and how many calls may take longer.
  - With `mcp.tool_call_timeout` set, no call goes on. Reading a resource, getting a
    prompt and a tool test in the platform never do.
  - A shorter `server.write_timeout` or `server.max_request_timeout` ends the call 10 seconds
    before that time.
- **Upstream addresses.** An upstream on a loopback, private, link-local or
  cloud-metadata address is refused (`egress_refused`) unless
  `mcp.egress.private_allow` lists it. A cloud-metadata address is refused
  even then.
- **Connectors runtime.** `mcp.egress.connectors_runtime` (environment
  `AGENTCC_CONNECTORS_RUNTIME_ADDR`) is one `host:port`, the address of
  `agentcc-connectors`. The gateway may dial it over plain http only for a
  server added from the catalog's `futureagi-rest` provider whose URL is
  exactly `http://<host:port>/<app>/mcp` for that app. Any other server URL,
  another app's path, a query, a redirect, or another host name for the same
  address is refused as private egress is. It is not a `private_allow` entry
  and opens nothing else, so the hosted profile accepts it. Cloud-metadata
  addresses are refused. Off unless set. The backend needs the same runtime as a
  URL, `AGENTCC_CONNECTORS_RUNTIME_URL=http://<host:port>`, to add these
  connectors. For connectors that people sign in to, it must be an https URL, or
  http on the machine itself (`localhost`).
- **Admin routes.** `GET /-/mcp/status`, `/-/mcp/tools`, `/-/mcp/resources`
  and `/-/mcp/prompts` take the organization as `org_id` in the query, and
  `POST /-/mcp/test` in its body; they need the admin token. Without
  `org_id` they answer 400 `missing_org_id`, and for an organization the
  gateway has no config for, 404 `org_not_found`. To read the config file's
  servers this way, set `mcp.static.org_id` and name that organization.
- **Turn it off.** With `mcp.enabled: false`, `/mcp` answers 404. When the
  platform reports MCP off for the deployment (reason `gateway_mcp_disabled`),
  the console shows "MCP is turned off on this gateway" on MCP tools and
  "Connectors aren't turned on" on Connectors.

### Local stdio servers

A server configured with `transport: stdio` runs as a separate local program
inside the gateway container. The gateway's answer-memory accounting does not
count the local program's memory, and its limit for large answers does not
cover replies read from the stdio program. The gateway reads one message of up to
`mcp.stdio.max_message_bytes` (16 MiB by default) into memory, but accepts it
only if it is at most 8 MiB; a larger one is refused and closes the connection.
Set `GOMEMLIMIT` (or `AGENTCC_GOMEMLIMIT` in standalone deployments) low enough
to leave room for the local process alongside the gateway.

## Independent deployment sub-features

MCP core is independent of three deployment gates. All three default to `false`.
They cannot be enabled by an organization config push. Enable a gate only after
that sub-feature's own acceptance walk passes; a passing core MCP walk does not
enable another feature.

| Environment variable                 | Gateway YAML (`mcp`)     | Hidden while OFF                                                                                                                                                             |
| ------------------------------------ | ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED` | `upstream_oauth_enabled` | Per-person and shared upstream OAuth connect, callbacks, client metadata, token retrieval and OAuth app registrations; Your accounts and OAuth registration/sign-in controls |
| `AGENTCC_MCP_CLIENT_OAUTH_ENABLED`   | `client_oauth_enabled`   | Gateway client OAuth authorize, DCR, token, consent, revoke, JWKS and authorization-server/protected-resource metadata                                                       |
| `AGENTCC_MCP_K2_APPS_ENABLED`        | `k2_apps_enabled`        | Google/Microsoft K2 OAuth apps and Arcade, including their catalogue entries and runtime endpoints                                                                           |

The gateway reads all three. `agentcc-connectors` reads only the K2 gate, so give
it the gateway's `AGENTCC_MCP_K2_APPS_ENABLED` value; the Helm chart passes
`mcpFeatures.k2Apps` to it as that variable. Set the other two gates in the
gateway's environment.
A present empty or malformed env value is OFF. A restart is required.
Configuration and stored credentials are retained; turning a feature OFF is not a
credential deletion or a revocation at a vendor.
Disabled feature APIs return `404` with `not_found`, before authentication wherever
the route alone identifies the feature. Discovery and catalogue responses omit it.
The Console reads runtime capabilities from `mcp-status.features` and fails closed:
a capability the status does not report counts as off, and the Console never offers
a disabled feature. `client_oauth` there is on only when the platform's switch is on
and the gateway serves the sign-in: `client_oauth_enabled` and `oauth.enabled`.

Client OAuth still needs `mcp.oauth.enabled`, its issuer and public URL configured.
The OAuth resource metadata then answers without a key, so that a client can read
where to sign in.
When client OAuth is OFF the gateway advertises no OAuth resource metadata and
accepts no OAuth bearer grant at `/mcp`; MCP clients use personal gateway API keys.
Static-credential apps, MCP servers, virtual servers, tool calls and the credential
vault remain available. A static-credential app has no OAuth control while upstream
OAuth is OFF. K2 OAuth apps need **both** K2 and upstream OAuth enabled, but neither
switch enables the other. Core platform MCP OAuth is a separate service; these
gates apply to the gateway's `/agentcc/mcp-oauth` authorization server.

### The Call log switch

The Call log (Connectors & MCP, Analytics & tool calls) lists the recorded tool
calls: all of the organization for an Owner or Admin, and only their own for
everyone else. It is on by default, also when a switch is empty. The backend reads
the two switches, not the gateway:

| Environment variable                     | What `false` does                                                                         |
| ---------------------------------------- | ----------------------------------------------------------------------------------------- |
| `AGENTCC_MCP_TOOL_CALL_EXPLORER_ENABLED` | The Call log page says that the log is off, and `/agentcc/mcp/tool-calls/` answers `404`. |
| `AGENTCC_MCP_TOOL_CALL_DOWNLOAD_ENABLED` | The log cannot be exported as CSV or JSON. The page stays.                                |

With Compose, set them in the `.env` file next to the Compose file and run
`docker compose up -d`; a `restart` keeps the old values. In Production, set them in
the file you pass with `--env-file` and run your usual production command. With
Helm, set them in `config.extraEnv`.

Calls are recorded even when the log is off, and MCP analytics still shows its
totals and its recent calls. Stop and Resume for one agent run are on the run's own
page (AI Gateway > Runs), and on the Call log page. A run without tool calls can be
stopped too, up to seven days after its last request, once its first request has
ended and when the organization stores its request logs. The gateway needs Redis for
it. A stopped run gets 402 `agent_run_stopped` for tool calls and for every call that
sets a model to work. A call that is under way at the stop is finished, but it is not
tried again and goes to no fallback model. A batch is not refused for a run in the
header of its submit, only for one in the body of an item. When the calls of a run have
several budget scopes, a stop reaches them all, and each is resumed by itself: put a `~`
before its name, `/agentcc/mcp/runs/~<budget scope>/resume/`. Otherwise the API is
`/agentcc/mcp/runs/<run scope>/stop/` and `/resume/`. Transcription, translation and runs
of the Assistants API read the run from a header only. The stop of a run is for the whole
organization, also when it is asked for with a key that is bound to one workspace.

### Apps that people sign in to

Some catalogue apps take a sign-in at the vendor instead of a key. An Owner or Admin
sets such an app up once, in one of two ways:

- **With your organization's own OAuth app.** You create it at the vendor and paste
  its Client ID and client secret.
- **By letting the vendor register Future AGI.** Nothing is created by hand. The page
  names the address that Future AGI registers at and asks first.

The second way is off on every deployment, Cloud and self-hosted, until an operator
turns it on. The backend reads the switch, not the gateway:

| Environment variable                   | Default | What `true` does                                                                                     |
| -------------------------------------- | ------- | ---------------------------------------------------------------------------------------------------- |
| `AGENTCC_MCP_APP_REGISTRATION_ENABLED` | off     | An Owner or Admin can set up an app whose vendor registers Future AGI, or reads its client document. |

It also needs `AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED`. Turned off again, no new sign-in
starts for an app that was set up this way; accounts that are connected go on working
until they are disconnected. Set it where you set the Call log switches above.

When an Owner or Admin removes such an app, its accounts stop working here at once. A
few minutes later the vendor is asked to revoke them, where it offers that. A vendor
that gives no answer is asked again once a day, for two weeks.

With some vendors, Google among them, revoking one account ends everything that the person
connected there. So this automatic request waits, the first one too, while the person who
signed the old account in has another working account at the same vendor on this
deployment, in any app and any organization. A shared account may have been signed in by
any admin. So a removed shared account also waits for every working account of its
organization at that vendor, and a removed personal account for the organization's shared
ones. The accounts of your end users are not part of that. Until then the old account's
tokens stay stored, encrypted, and no request uses them. Two people who signed in to one
and the same vendor account cannot be told: for them, revoking one can still end the other.

Only the automatic request waits. What somebody does here asks the vendor at once and can end
the person's other accounts there: **Disconnect**, signing in again to the removed app with
a personal account, a sign-in that finishes after it was cancelled, and ending an end user's
account.

The client that a vendor registered is one for the whole deployment: every organization
signs in to that vendor with it. After the vendor revoked or changed it, an operator
makes the deployment forget it with
`python manage.py forget_upstream_client --issuer <issuer> --redirect <address>`, and the
next sign-in registers a new one. **This reaches the accounts of every organization at
that vendor.** If the client had a secret, all these people have to sign in again as soon
as their present tokens end. If it had none, their accounts go on only while the vendor
still knows the old client. The command says how many accounts there are.

A sign-in works only when the deployment can finish it and use the account. If
something is missing, the sign-in does not start and says so:

- **An https address.** The vendor sends people back to `BASE_URL`, so that must be
  `https://`, or `http://localhost` on your own machine.
- **The gateway's way to the accounts.** Set `AGENTCC_MCP_DJANGO_SECRET` for the
  backend and the gateway, and `AGENTCC_MCP_DJANGO_BASE_URL` for the gateway.

If a proxy lets only some paths through, let through everything below
`/agentcc/mcp/connect/callback/`, and `/agentcc/mcp/connect/client.json` with everything
below `/agentcc/mcp/connect/client/`. A vendor that does not name itself in its answer
has an address of its own there, so that no other vendor's answer is taken for its own.

Not every vendor works with every install:

- Some send people back to public https addresses only.
- Some read Future AGI's client document, so they must reach your `BASE_URL` from the
  internet.
- Some admit only apps they have approved. The page says so before the set-up.

### Known issues when a gate ships OFF

- **W08:** Upstream OAuth app connections are not available in this deployment;
  use static bearer/API-key apps or custom MCP servers with static credentials.
- **W09:** OAuth sign-in by MCP clients is not available in this deployment;
  authenticate to gateway MCP endpoints with a personal gateway API key.
- **W10:** Google, Microsoft and Arcade K2 OAuth apps are not available in this
  deployment; MCP core and static-credential apps remain available.
