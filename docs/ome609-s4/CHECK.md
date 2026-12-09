# OME-609 S4: Omega gateway docs, command check

Branch `fa/ome609-s4-docs` from `abe4cfdc0d09f2b0d3bf3b53fc743c30cf27d1bc`
(fa/final13-1057). Docs only: `INSTALLATION.md`, `services/omega-gateway/README.md`,
`deploy/README.md`, and this file.

## What changed

- `INSTALLATION.md`
  - new `## Omega gateway (optional)`: what it is for, that no Compose install
    starts it (Helm only with `omega.enabled`), when you need it, the whole path
    (Omega EE, signing key pair, session exchange, product admission, gateway,
    proxy route), start commands (Node.js 22+, `--env-file` with a copy of
    `config/local.env.example`, port 8088), the lines to set (including
    `OMEGA_ASSERTION_JWKS_FILE`), the `/healthz` and `/readyz` checks with what
    each failure means and the next command, a start-failure table, a Caddy
    route on a free loopback port, and cloud mode for servers;
  - pointers: Contents entry, a row `Omega gateway (/omega/api)` in the
    Deployment modes table, a paragraph at the top of `## Services and what they do`;
  - Troubleshooting: `### No Agent infrastructure (Omega) group, or /omega/api/healthz answers {"live":false}`.
- `services/omega-gateway/README.md`: the opening repeats INSTALLATION.md's first
  three paragraphs word for word and links to the section; channel routes are
  excepted from the one-assertion sentence; the Modes section says local mode
  without a JWKS refuses signed-in requests `503 verification_unavailable`.
- `deploy/README.md`: `### Omega gateway` under Reverse proxy + TLS: the overlay
  has none, where to set it up, the proxy route rules (path unchanged,
  unbuffered, no query strings logged), and a direct then proxied check.

## Command check (clean checkout, Node 22 on the fleet VM)

Node v22.23.5 (nodejs.org tarball, SHA-256 checked), Caddy v2.11.9 (release
tarball, checksum checked). No Omega EE and no Future AGI stack run on this VM:
`/readyz` therefore fails at first, and a stub stands in for the UI's
`/omega/api/healthz` answer (`{"live":false}`, as `deploy/standalone/nginx.conf`
returns) and, in the second run, for Omega EE and the exchange. Paths are
scratch paths under `/tmp/o609/home` (the docs use `~`). No env values are
printed beyond the template's own loopback defaults.

### Run 1: the documented steps at the tip

```text
## clean checkout
$ git -C /srv/fleet/work/w1 worktree add --quiet --detach /tmp/o609/clean <tip>
  exit 0
$ git rev-parse HEAD
  <tip>
  exit 0
$ git status --porcelain | wc -l
  0
  exit 0
## install
$ node --version
  v22.23.5
  exit 0
$ grep -c '"dependencies"' services/omega-gateway/package.json
  0
  exit 1
## signing key pair (step 2)
$ openssl genrsa -out /tmp/o609/home/omega-issuer.pem 2048 2>/dev/null && chmod 600 /tmp/o609/home/omega-issuer.pem
  exit 0
$ node -e 'const c=require("node:crypto"),fs=require("node:fs");const k=c.createPublicKey(fs.readFileSync(process.argv[1]));fs.writeFileSync(process.argv[2],JSON.stringify({keys:[{...k.export({format:"jwk"}),kid:process.argv[3],alg:"RS256",use:"sig"}]})+"\n")' /tmp/o609/home/omega-issuer.pem /tmp/o609/home/omega-issuer.jwks.json omega-1
  exit 0
$ python3 -c 'import json,sys;k=json.load(open(sys.argv[1]))["keys"][0];print(sorted(k), "private parts:", any(x in k for x in "dpq"))' /tmp/o609/home/omega-issuer.jwks.json
  ['alg', 'e', 'kid', 'kty', 'n', 'use'] private parts: False
  exit 0
## gateway config (copy the template, uncomment the JWKS line)
$ cp services/omega-gateway/config/local.env.example /tmp/o609/home/omega-gateway.env
  exit 0
$ sed -i 's|^# OMEGA_ASSERTION_JWKS_FILE=.*|OMEGA_ASSERTION_JWKS_FILE=/tmp/o609/home/omega-issuer.jwks.json|' /tmp/o609/home/omega-gateway.env && grep -c '^OMEGA_ASSERTION_JWKS_FILE=' /tmp/o609/home/omega-gateway.env
  1
  exit 0
## start
$ node --env-file=/tmp/o609/home/omega-gateway.env services/omega-gateway/src/server.mjs &
  first stdout line: {"event":"omega-gateway.listening","listener":"app","url":"http://127.0.0.1:8088","mode":"local","rateStore":"memory","otlp":false}
## health
$ curl -sS -w ' %{http_code}\n' http://127.0.0.1:8088/healthz
  {"live":true} 200
  exit 0
$ curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8088/healthz
  200
  exit 0
$ curl -sS -w ' %{http_code}\n' http://127.0.0.1:8088/readyz
  {"ready":false,"checks":{"ee":"fail","exchange":"fail"},"requestId":"06d8ec2b0d4f87a537123b24569a851a"} 503
  exit 0
$ curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8088/readyz
  503
  exit 0
$ ss -ltnH 'sport = :8088' | awk '{print $4}'
  127.0.0.1:8088
  exit 0
## failure cases
$ node services/omega-gateway/src/server.mjs 2>&1 | grep -m1 ^Error
  Error: OMEGA_SESSION_EXCHANGE_URL is required for tenant-bound sessions
  exit 1
$ node --env-file=/tmp/o609/home/nope.env services/omega-gateway/src/server.mjs
  node: /tmp/o609/home/nope.env: not found
  exit 9
$ node --env-file=/tmp/o609/home/omega-gateway.env services/omega-gateway/src/server.mjs 2>&1 | grep -m1 ^Error
  Error: listen EADDRINUSE: address already in use 127.0.0.1:8088
  exit 1
$ ss -ltnpH 'sport = :8088' | grep -o 'users:(("[a-z]*"'
  users:(("node"
  exit 0
## proxy route (Caddyfile from the docs; a stub serves the UI's /omega/api/healthz answer on 3000)
$ caddy validate --config /tmp/o609/home/Caddyfile --adapter caddyfile 2>&1 | tail -1
  Valid configuration
  exit 0
$ curl -sS http://localhost:3080/omega/api/healthz
  {"live":true}
  exit 0
$ ss -ltnH 'sport = :3080' | awk '{print $4}'
  127.0.0.1:3080
  exit 0
$ curl -sS http://127.0.0.1:3000/omega/api/healthz
  {"live":false}
  exit 0
## stop (Ctrl-C = SIGINT)
$ kill -INT <gateway pid>
  exit 0
  last stdout line: {"event":"omega-gateway.stopped","streamsEnded":0,"abandoned":0,"drainMs":0}
```

`grep -c '"dependencies"'` printing `0` (grep exit 1) is the check that
`package.json` declares no npm dependencies.

### Run 2: readiness with stubs, exported variables over the file

```text
$ (stubs: Omega EE /readyz 200 application/json {"status":"ready","ready":true} on 127.0.0.1:18431; exchange answering 401 on 127.0.0.1:18400)
$ PORT=18188 OMEGA_REMOTE_BASE_URL=http://127.0.0.1:18431 OMEGA_SESSION_EXCHANGE_URL=http://127.0.0.1:18400/accounts/omega/session-exchange/ node --env-file=$HOME/omega-gateway.env services/omega-gateway/src/server.mjs &   # exported values win over the file
  first stdout line: {"event":"omega-gateway.listening","listener":"app","url":"http://127.0.0.1:18188","mode":"local","rateStore":"memory","otlp":false}
$ curl -sS -w ' %{http_code}\n' http://127.0.0.1:18188/readyz
  {"ready":true,"checks":{"ee":"ok","exchange":"ok"}} 200
  exit 0
$ (stubs again, Omega EE now answering the same body as text/plain)
$ curl -sS -w ' %{http_code}\n' http://127.0.0.1:18188/readyz
  {"ready":false,"checks":{"ee":"fail","exchange":"ok"},"requestId":"694aa8205a7ac36237857f5ac06c504c"} 503
  exit 0
$ (Omega EE back to application/json, no gateway restart; after the 2 s cache)
$ curl -sS -w ' %{http_code}\n' http://127.0.0.1:18188/readyz
  {"ready":true,"checks":{"ee":"ok","exchange":"ok"}} 200
  exit 0
  gateway exit 0
```

This shows `/readyz` turning `200` with both dependencies up, failing `ee` on a
non-JSON content type with the right body, recovering without a restart, and
exported `PORT`/URLs winning over `--env-file`.

## Rubric self-scores (walk-lead docs rubric 11-28)

Integer 1-5 against AWS, GCP and Fly.io operator docs. Step S4 (clarity of how
a self-hoster finds and starts the Omega gateway).

| Rubric line                                                | Score     | Why                                                                                                                                                                                                                                  |
| ---------------------------------------------------------- | --------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| FIND: from the index/nav without knowing the path          | 4         | Contents entry, Deployment modes row, Services paragraph, Troubleshooting heading, the README opening and deploy/README all link to `#omega-gateway-optional`; headings carry "Omega gateway", "/omega/api", "Agent infrastructure". |
| READ: clear, placed where a reader looks, actionable       | 4         | Numbered whole path; every command in the form for this install (local Node start, Compose `app`/`backend`, Helm `omega.enabled`).                                                                                                   |
| ACCURACY: code does what the page says                     | 4         | Each claim checked against code (config.mjs, server.mjs, lifecycle.mjs, product-wall.mjs, assertion.mjs, flags.js, gatewayProbe.js, nginx.conf, ports.sh) and runs 1 and 2 above.                                                    |
| CONSISTENCY: other pages on the same point                 | 4         | The three pages say the same in the same words; the template's dev-only comment is called out. One out-of-scope contradiction remains (KNOWN LIMIT 2).                                                                               |
| Operator lines have 4 parts (run, see, if it fails, where) | 4         | Start, `/healthz`, `/readyz` (`ee`, `exchange`), the three start errors and the proxy check each give the command, the exact output and the next step.                                                                               |
| Undefined names                                            | 4         | Omega EE, session exchange, key pair, product admission, local vs cloud mode are each defined where first used; switches named (`VITE_OMEGA_CONSOLE`, `OMEGA_GATEWAY_BASE_PATH`, `OMEGA_ASSERTION_JWKS_FILE`).                       |
| Self-host vs default-stack forms                           | 4         | Standalone and Distributed (`app`/`backend`), production Compose (deploy/README), Helm (`omega.enabled`).                                                                                                                            |
| Site build                                                 | n/a       | Markdown only; Prettier 3 reports no new formatting differences in the changed text.                                                                                                                                                 |
| Axes: clarity / accuracy / findability                     | 4 / 4 / 4 | After the review round below.                                                                                                                                                                                                        |

A 5-lens review (first-time self-hoster, on-call operator, security/docs
reviewer, code accuracy, cross-page consistency) of the first version scored it
clarity 3, accuracy 2-3, findability 4. Its findings, all applied:
the proxy example used 8090 (the agentcc LLM gateway's port), now 3080 bound to
127.0.0.1; a JWKS is needed even in local mode for real requests; the
session-exchange variables, key pair and product admission were missing; the
cloud base path and the proxy's query-string log rule were missing; "no install
starts it" contradicted Helm; `VITE_OMEGA_CONSOLE` accepts `1`/`true`/`0`/`false`
and auto; the readiness and start-failure lines now say what each failure does
and does not prove.

## KNOWN LIMITS (exact next step)

1. The Compose step for the session exchange (the three
   `OMEGA_SQUAD_DELEGATION_*` variables and the PEM mount in
   `docker-compose.override.yml`) was not executed: this VM has no Docker, and
   compose files were out of bounds for this round. Next step: on a Docker host
   with a Standalone install, add the override, run `docker compose up -d`, and
   check that a signed-in `POST /accounts/omega/session-exchange/` answers 200,
   not 503; if the PEM ownership rule refuses the bind mount, document the
   `chown` to the API's uid.
2. `deploy/env-reference.toml` (`VITE_OMEGA_CONSOLE`, default
   `"empty: no Omega product shows"`) contradicts the code's auto mode
   (`frontend/src/sections/omega/shell/flags.js`: unset follows the gateway's
   `/healthz`). Out of this round's scope (3 docs only). Next step: set that
   default to `"empty: shown when /omega/api/healthz answers {\"live\":true}"`
   and regenerate the configuration reference.
3. No Omega EE is available here, so no signed-in request went end to end; the
   `503 verification_unavailable` and `404 product_not_admitted` texts are
   quoted from `product-wall.mjs` and its tests, not observed.
