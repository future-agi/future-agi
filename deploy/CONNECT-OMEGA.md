# Connect Omega to Future AGI

For an Omega EE that runs on a machine of its own. Sandboxes and Deployments
need that, because whoever controls Omega EE's Docker engine controls its
machine. To run Omega EE next to Future AGI for the Console alone, use
[Add Omega with the installer](README.md#add-omega-with-the-installer): it sets
everything below by itself.

A published Future AGI image can be older than this checkout and have no sign-in
for Omega: `/accounts/omega/session-exchange/` then answers 404. Build Future AGI
from this checkout instead (`./bin/install --from-source`).

Future AGI, its Omega gateway and Omega EE trust each other through two things:

- **A key pair.** Future AGI signs a short session for each signed-in person
  with the private key. The gateway and Omega EE check it with the public keys
  and the name of the signer, the issuer.
- **A shared secret.** The gateway signs its request for Omega EE's list of
  routes with it, and Future AGI the events that tell Omega EE when a person was
  removed. With two different secrets the Console stays closed.

## 1. Make the keys

On the Future AGI machine, in the checkout (a new checkout first needs
`cp .env.example .env`):

```bash
./services/omega-gateway/scripts/init-keys.sh
```

Put the four lines it prints into `.env`, and choose the issuer. It has to
start with `https://`; nothing is fetched from it, so any name of yours will do:

```bash
OMEGA_ASSERTION_ISSUER=https://futureagi.example.com/omega
```

## 2. Give Omega EE its two files

Write what Omega EE trusts, with the same issuer:

```bash
printf '{"schemaVersion":"omega-host-assertions/v1","issuer":"%s","audience":"omega-squad","jwks":%s,"bindings":[],"justInTime":true}\n' \
  "https://futureagi.example.com/omega" "$(cat .futureagi-omega/issuer.jwks.json)" \
  > .futureagi-omega/host-assertions.json
```

Copy `host-assertions.json` and `host-events-secrets.json` from
`.futureagi-omega` to the Omega EE machine. Give them mode `0600` and the user
Omega EE runs as (user id 1000 in its image). Leave `issuer.pem`, the private
key, where it is.

## 3. Omega EE's settings

```bash
OMEGA_RELEASE_PROFILE=selfhost
OMEGA_OS_API_KEY=<a long random value: openssl rand -hex 32>
OMEGA_EE_INTERNAL_TOKEN=<another one>
OMEGA_OS_ALLOWED_HOSTS=omega.example.com
OMEGA_ACCOUNTS=1
OMEGA_ACCOUNTS_ADMISSION_POLICY=invite_only
OMEGA_WORKSPACE_TENANCY=per-caller
OMEGA_HOST_ASSERTIONS_ENABLED=1
OMEGA_HOST_ASSERTIONS_CONFIG=/etc/omega-ee/host-assertions.json
OMEGA_HOST_EVENTS_SECRETS_FILE=/etc/omega-ee/host-events-secrets.json
```

`OMEGA_OS_ALLOWED_HOSTS` is the host of Omega EE's address as Future AGI calls
it, with the port when the address has one (`omega.example.com:8787`). The two
files are named by their path as Omega EE sees it, inside its container when it
runs in one.

How to run Omega EE, its model and its other settings are in its own guide. The
settings that turn Sandboxes on are in
[Sandboxes on Omega EE](../INSTALLATION.md#sandboxes-on-omega-ee-optional), and
those for Deployments in
[Provision the dedicated deployments engine](../INSTALLATION.md#provision-the-dedicated-deployments-engine-optional).

On an Omega EE that is connected to Future AGI, sandboxes have no internet access
until you switch it on.
[Internet access for sandboxes](../INSTALLATION.md#internet-access-for-sandboxes)
says how, and what they can reach then.

Agents can work on the repositories of the Git hosts you name, for example
`OMEGA_REPOSITORY_HOSTS=github.com,gitlab.com`. Without this setting a connected
Omega EE allows none, and the Console does not offer repositories. A Git host in
your own network cannot be used there.

## 4. Future AGI's settings

In `.env`, next to the lines of step 1:

```bash
OMEGA_REMOTE_BASE_URL=https://omega.example.com
OMEGA_OS_API_KEY=<the value Omega EE has>
OMEGA_EE_INTERNAL_TOKEN=<the value Omega EE has>
# The address people open Future AGI on, unless it is http://localhost:3000:
OMEGA_ALLOWED_ORIGINS=https://futureagi.example.com
```

Over plain `http`, which only a network of your own should carry, also name the
machine: `OMEGA_GATEWAY_LOCAL_HOSTS=192.0.2.20`.

The gateway serves the Console's files, also with Omega EE elsewhere: put the
`futureagi/omega-console-static:local` image on the Future AGI machine
([how to build it](README.md#add-omega-with-the-installer)), or set
`OMEGA_CONSOLE_STATIC_IMAGE`.

## 5. Start

```bash
./bin/install --with-omega
```

Add `--from-source` when the release named in the checkout has no sign-in for
Omega yet; the installer says so. It checks the settings before it changes
anything, starts the gateway and the Console, and ends when the gateway reaches
Omega EE.

When a setting, or what a key file holds, does not fit, only Omega stays off:
the installer ends with 1 and Future AGI runs. Look right after the run, because
the log also keeps complaints from earlier ones:

```bash
docker compose logs --since 10m omega-keys-init omega-gateway
```

It names the setting. When it names none, the two sides do not fit together:
step 6 and its table show where.

Two things concern Future AGI too. Without `OMEGA_HOST_EVENTS_SECRETS_FILE`,
`OMEGA_ASSERTION_JWKS_FILE` or `OMEGA_GATEWAY_ROUTE_POLICY_FILE` in `.env`,
Compose refuses every command and says which one is missing. And a path Compose
cannot mount keeps Future AGI from starting
([how to write the paths](README.md#required-settings-env)).

## 6. Check the connection

Make a new key under **Keys** in the app (the system key that is listed there
already does not work for Omega) and call Omega with it, on the address you open
Future AGI on:

```bash
export FI_API_KEY=the-new-api-key FI_SECRET_KEY=its-secret-key
curl -s http://localhost:3000/omega/api/readyz
curl -s -H "X-Api-Key: $FI_API_KEY" -H "X-Secret-Key: $FI_SECRET_KEY" \
  http://localhost:3000/omega/api/workspace/capabilities
docker compose exec -u 10001 -e SERVICE_TYPE=bootstrap -e STARTUP_DB_MUTATION_MODE=operator \
  app python manage.py drain_omega_host_events --status
```

The first answers `"ready":true`. The second goes the whole way, as a person
does, and answers with `"schemaVersion": "omega-workspace/v1"`. The third shows
the events about removed people: `"channel": "ready"` and nothing under
`last_errors`. On Distributed, write `backend` in place of `-u 10001` and `app`:
as another user the command cannot read the secret and says `misconfigured`.

None of the three uses the two keys of step 4. Ask Omega EE itself about the first
one, with `OMEGA_OS_API_KEY` set in this terminal to the value in `.env`. `200` is
right; `401` means that the two sides have different values:

```bash
curl -s -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $OMEGA_OS_API_KEY" https://omega.example.com/os/status
```

Compare `OMEGA_EE_INTERNAL_TOKEN` without showing it. This prints a short code for
the token that Future AGI has; run the part between the single quotes in Omega EE's
own container too. The codes are equal when the tokens are, and `e3b0c44298fc`
means that there is none. On Distributed, write `backend` in place of `app`:

```bash
docker compose exec -T app \
  sh -c 'printf %s "$OMEGA_EE_INTERNAL_TOKEN" | tr -d "[:space:]" | sha256sum | cut -c1-12'
```

| What you see | What to look at |
| --- | --- |
| `minted_wrong_issuer` | `OMEGA_SQUAD_DELEGATION_ISSUER` is set in `.env` and differs from `OMEGA_ASSERTION_ISSUER`. Remove it. |
| `assertion_invalid` | Omega EE's `host-assertions.json` has another issuer or other public keys. Make it again (step 2) and restart Omega EE. |
| `manifest_temporarily_unavailable` or `omega_remote_unreachable` | Omega EE does not run, or is not at `OMEGA_REMOTE_BASE_URL` (its host or port). It does not start without `OMEGA_ACCOUNTS=1` or with host assertions off; its log says why. |
| `route_not_in_manifest` and `"ee":"fail"` | Omega EE answers but refuses the name it is called by: `OMEGA_OS_ALLOWED_HOSTS`. |
| `route_not_in_manifest` and `"ee":"ok"` with `"manifest":"closed"` | Omega EE has another `host-events-secrets.json`. Copy it again (step 2) and restart Omega EE. |
| `ee_refused_signature` under `last_errors` | The same. It shows a minute or more after a person was removed; the waiting events are sent once the files are the same. |
| `misconfigured` from the third command, run exactly as above | Future AGI cannot use the shared secret, mostly because a space or a line break surrounds it in `host-events-secrets.json`, or because `OMEGA_HOST_EVENTS_KEY_ID` names no key there. `docker compose logs omega-keys-init` says which. Put the name right in `.env`, or repair the file and copy it to Omega EE too (step 2), and [start the services on both sides again](README.md#required-settings-env). |
| `no_bearer` or `invalid_api_key_headers` | `FI_API_KEY`, `FI_SECRET_KEY` or both are not set in this terminal. |
| `exchange_refused` | The two values are not a key of this Future AGI: the example words are still there, or the two are swapped. Copy them again from **Keys**. |
| `omega_key_not_admitted` | That key is not for Omega. Make a new one under **Keys**. |
| `not_found` for `/workspace/capabilities` | `OMEGA_WORKSPACE_TENANCY=per-caller` is missing at Omega EE. |

Then open `<your address>/dashboard/console`. Chats there need a model at Omega
EE; without one the Console says that no model is set up.

## Without the Compose overlay

The overlay gives each service the settings above under its own names. A Future
AGI API or a gateway you start yourself needs them spelled out. These are the
keys and addresses; everything else the overlay sets is in
`docker-compose.omega.standalone.yml` in this folder:

| Service | Setting | Value |
| --- | --- | --- |
| Future AGI's API | `OMEGA_SQUAD_DELEGATION_ISSUER` | the issuer |
| | `OMEGA_SQUAD_DELEGATION_KEY_ID` | `selfhost-1`, the `kid` in `issuer.jwks.json` |
| | `OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE` | path of `issuer.pem` |
| | `OMEGA_EE_INTERNAL_URL` | Omega EE's address |
| | `OMEGA_OS_API_KEY`, `OMEGA_EE_INTERNAL_TOKEN` | the values Omega EE has |
| Future AGI's API and workers | `OMEGA_HOST_EVENTS_URL` | Omega EE's address and `/host/events` |
| | `OMEGA_HOST_EVENTS_KEY_ID` | `selfhost-1`, the name of the key in `host-events-secrets.json` |
| | `OMEGA_HOST_EVENTS_SECRET_FILE` | path of a file that holds only the secret of that key |
| | `OMEGA_HOST_EVENTS_ALLOW_HTTP` | `1` when that address is plain `http` |
| The gateway | `OMEGA_GATEWAY_MODE` | `local-container`, also when it runs without a container |
| | `OMEGA_GATEWAY_BASE_PATH` | `/omega/api` |
| | `OMEGA_GATEWAY_ROUTE_POLICY_FILE` | path of `services/omega-gateway/config/selfhost-route-policy.json` |
| | `OMEGA_ALLOWED_ORIGINS` | the address people open Future AGI on |
| | `OMEGA_GATEWAY_LOCAL_HOSTS` | the hosts among these addresses that use plain `http`, other than this machine |
| | `OMEGA_REMOTE_BASE_URL` | Omega EE's address |
| | `OMEGA_SESSION_EXCHANGE_URL` | the API's address and `/accounts/omega/session-exchange/` |
| | `OMEGA_ASSERTION_ISSUER` | the issuer |
| | `OMEGA_ASSERTION_JWKS_FILE` | path of `issuer.jwks.json` |
| | `OMEGA_HOST_EVENTS_SECRETS_FILE` | path of `host-events-secrets.json` |

Future AGI refuses a secret file that another user owns or can read. When two
services run as different users, give each its own copy with mode `0600`. That
is what the overlay does.
