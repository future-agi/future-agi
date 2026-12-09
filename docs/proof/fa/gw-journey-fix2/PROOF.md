# Gateway fix 2 (#19885): proof

Branch `fa/gw-journey-fix2` from `fa/final34-o28` 42ccd7b9ffff497c5e2dfbf30a7a904939681519. Frontend and e2e only; no Go, Python or API change, so no status code changed.

## Items

| item                                                      | was | commit                                   | verifier verdict                                                                                                                                                    | score      |
| --------------------------------------------------------- | --- | ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------- |
| e. Member can't change config                             | 3   | 8da1d644fb9e635289a8db54b6f6629c18519bd8 | round 1 BLOCK (2 issues). The Keys issue was fixed before commit; the Models catalog issue is open, see below. No second verifier round: the time limit came first. | tests only |
| c1. MCP registry: reason once + Use this server           | 3   | 78b6137941f33e3eae11baef0545e29d33ad798c | PASS (adversarial verifier, no blocking issues)                                                                                                                     | tests only |
| h-rest. Overview base URL + copy; Logs chart title bucket | n/a | 339a895b2fce2b9c4ee7ebfb696fc3e3a1af5b6d | PASS (adversarial verifier, no blocking issues)                                                                                                                     | tests only |

### e. Member can't change config

- `GatewayAdminNotice` (components/GatewayAdminNotice.jsx) shows one visible line under the page title for an org Member (level 3) or Viewer (level 1): "Only an Owner or Admin can make changes here. Ask an Owner or Admin of this organization." It shows nothing for Owner/Admin (level 8 or above) and nothing while the role is not loaded, so Admins never see it flash. It is plain helper text, not a tooltip. Disabled write controls keep their "Owner or Admin only" tooltip and accessible name (GatewayAdminOnly and GatewayWriteControls are unchanged).
- `GatewayPageFrame` has an `adminNotice` prop and loads the notice lazily, because a static import pulled OrganizationContext and the snackbar provider into every frame part and broke two FeedbackWidget suites that mock notistack. GatewayPageFrame.imports.test.jsx pins this.
- Pages that pass `adminNotice`: Budgets, Connectors (both frames), Custom properties, Fallbacks, Guardrails, MCP tools (one frame around every tab, so Registry shows it too), Alerts, Providers, Gateway settings, Webhooks and Auto routing.
- **Request-access path: text only.** The product's members page `/dashboard/settings/user-management` is wrapped in `RoleProtection allowedRoles={["Owner","Admin"]}` (frontend/src/routes/sections/dashboard.jsx:833). The other pages that list members (manage-team, the workspace list, workspace members) are Owner, Owner/Admin or workspace_admin only. The settings `users` routes list traced end users. A Member therefore has no page to link to that lists the org's Owners and Admins.
- Verifier round 1 BLOCKED on two points:
  1. **API keys.** The notice sat above the enabled Create key button, but a Member creates and revokes their own personal keys there. **Fixed:** the Keys page no longer gets the notice, and AdminNotice.pages.test.js lists API keys with the pages that do not show it.
  2. **Models catalog.** When managed models are on, the catalog's managed-models switch is admin-gated, but the catalog page has no notice. **Not fixed** because the run's time limit came first. The switch keeps its own local explanation and tooltip. Resume line: pass `adminNotice` on the ModelCatalogPage.jsx frame (line ~544) only while the managed-models card is shown, and drop the card's local duplicate.
- Non-blocking note: Auto routing also keeps the older permissions footer in AutoRoutingTab.jsx:615 beside the new notice.

### c1. MCP registry

- RegistryTab.jsx no longer prints its own "Owner or Admin only" line. The MCP page's notice from item e, shown once above every tab, is now the only visible reason, and it says who to ask. The disabled Add entry keeps its GatewayAdminOnly tooltip and accessible name. The row menu keeps "Only an Owner or Admin can edit or remove entries." The Member empty-state description no longer repeats who adds entries.
- **Use this server.** An approved entry's row menu offers it. For an Owner or Admin it sets `?tab=servers&add=1` and carries the entry in the router navigation state, so no entry value lands in the URL. ServersTab then opens its add dialog filled in from the entry:
  - server ID derived from the registry name (io.github.acme/weather becomes weather, cut to the server ID rule)
  - URL from remote_url
  - transport, with streamable-http mapped to http and sse kept as sse
  - a caption naming the registry entry and its version, because the gateway server config has no version field. (Commit 78b61379's message says the version goes "in the description"; it is actually shown in that caption.)
- A Member sees Use this server disabled with the reason. Entries that are not approved, or have no URL, show it disabled with why.
- **e2e.** GW-E2E-043 (e2e/flows/gateway/mcp/registry.spec.ts:176) changed in the same commit. It now asserts `page.locator('p').filter({ hasText: /^Only an Owner or Admin can make changes here\. Ask an Owner or Admin of this organization\.$/ })` with `toHaveCount(1)` and visible, and checks that Use this server is disabled in the Member's menu. `tsc --noEmit` in e2e/ passed (rc 0). `node scripts/flow-catalog.mjs` rewrote FLOWS.md with no diff, so FLOWS.md is unchanged. `yarn typecheck` and `yarn catalog` refuse to start on this VM because of the node engine check (22.11 < 22.18), so the same commands ran through node directly. Playwright was not run.

### h-rest. Console polish

- **Overview endpoint.** The Console does not proxy the gateway on its own origin: frontend/nginx.conf has no /v1 or /gateway route, vite.config.js has no proxy, and the docker-entrypoint config.js carries no gateway URL. The address the Console knows is therefore the one the gateway reports (`base_url`). The Endpoint row now behaves like this:
  - **Callable public URL:** shown with Copy, as before.
  - **Confirmed self-hosted, gateway reports any http(s) URL** (localhost, loopback or an in-cluster name): shown with a working Copy button and the caption "As reported by the gateway…". The quickstart uses the same address.
  - **No URL known** (hosted with none or a local default, self-hosted reporting nothing, or deployment mode unconfirmed): the placeholder is labelled "Example:" and keeps its note. There is no copy button.
  - snippetBaseUrl.js is unchanged, so Keys, Models and Auto routing behave as before. The copy button keeps its name "Copy endpoint", which matches Settings > General.
- **Logs chart title.** The volume API states the bucket it cut in `result.granularity`. The title now names that bucket and falls back to the requested window's size. In RequestVolumeStrip.jsx two adjacent lines changed, the visible title and the chart's aria-label title, and each gained the same `displayed` argument so the two can't disagree. Nothing else changed in the Logs view. The gateway logging plugin, the log/trace readers and the Logs/Traces list views are untouched (#19797).

## RED first

- **e:** run against the unchanged code, the new tests failed:
  - GatewayAdminNotice.test.jsx: load error, the component did not exist
  - GatewayPageFrame.adminNotice: 4 total, 2 failed
  - AdminNotice.pages: 17 total, 12 failed
  - AdminNotice.providers: 4 total, 4 failed
  - AdminNotice.settings: 4 total, 4 failed
  - GatewayPageFrame.imports: load error with a static import; passes with the lazy one
- **c1:** a scratch worktree at 8da1d644 (item e) held only c1's test files. All five failed:
  - RegistryTab.useServer: no "Use this server" menuitem
  - RegistryTab.test: the old loose reason line was still present
  - ServersTab.test: 1 of 18 failed, the add form was not filled in
  - AddMCPServerDialog.registryPrefill: fields were not filled in
  - registryPrefill.test: load error, the module did not exist
- **h-rest:** run against the unchanged code:
  - GatewayOverviewSection.test: 6 total, 5 failed
  - OverviewPage.test: 85 total, 11 failed
  - RequestVolumeStrip.test: 12 total, 1 failed (a 2-hour window asks for minutes, the API answers "hour", and the title still said "per minute")
  - requestVolume.test: 5 total, 1 failed

## Hook checks by name (.lintstagedrc.cjs) over all 40 files changed in 42ccd7b9..339a895b

| check                       | checked                         | passed                                | failed |
| --------------------------- | ------------------------------- | ------------------------------------- | ------ |
| check-staged-safety.mjs     | 40                              | 40                                    | 0      |
| lint-staged-python.sh       | 0 (no Python changed)           | -                                     | -      |
| lint-staged-frontend.mjs    | 39                              | 39 (prettier unchanged, eslint clean) | 0      |
| lint-staged-root-format.mjs | 8 (basename match `*.{js,...}`) | 8                                     | 0      |

The husky pre-commit hook (lint-staged) also ran on each commit and passed; no hook was skipped. No Go files changed, so gofmt -l and go vet have nothing to check. No Python files changed, so pytest has nothing to check either.

gitleaks v8.21.2, config-free (`git log -p 42ccd7b9..HEAD | gitleaks stdin`, so the repo's .gitleaks.toml and .gitleaksignore are not read): no leaks found.

## F2: per-suite counts at both arms

There are no Go or Python changes, so there is nothing to run for `go test -race` or pytest. Vitest ran one file per run, at base 42ccd7b9 (a scratch worktree) and at the tip. The file set is every test file in the directory of each changed frontend file, plus that directory's `__tests__`, taken from both arms. That makes 565 files. Totals below are total/passed/failed.

**Tip arm partial (KNOWN LIMIT): 184 of 565 files were NOT RUN at the tip** and **10 at base**. The 150-minute limit ran out with this VM at load ~25 on 8 CPUs. The tip arm ran against the working tree from 08:31Z. Files in keys/, components/frame/ and mcp/ whose run finished before the 08:45Z Keys change were re-run after it. A file that was not run is listed as NOT RUN, never as passing. Resume lines: in tip-run-notrun.txt and base-run-notrun.txt beside this file. Run each file with `cd frontend && node_modules/.bin/vitest run <file>` at 339a895b (tip) or 42ccd7b9 (base).

| folder (dir + **tests**) | files | base total/passed/failed | tip total/passed/failed |
| ------------------------ | ----- | ------------------------ | ----------------------- |
| gw                       | 16    | 194/192/2                | 195/193/2               |
| gw/budgets               | 30    | 172/172/0                | 172/172/0               |
| gw/components            | 20    | 333/333/0                | 340/340/0               |
| gw/components/frame      | 16    | 67/67/0                  | 97/97/0                 |
| gw/connectors            | 60    | 636/630/6                | 636/630/6               |
| gw/constants             | 3     | 6/6/0                    | 6/6/0                   |
| gw/custom-properties     | 15    | 89/89/0                  | 89/89/0                 |
| gw/fallbacks             | 8     | 91/91/0                  | 91/91/0                 |
| gw/guardrails            | 24    | 378/378/0                | 378/378/0               |
| gw/keys                  | 52    | 352/352/0                | 352/352/0               |
| gw/logs                  | 71    | 387/387/0                | 135/135/0               |
| gw/mcp                   | 38    | 506/502/4                | 0/0/0                   |
| gw/mcp/registry          | 4     | 67/67/0                  | 79/79/0                 |
| gw/mcp/servers           | 31    | 186/186/0                | 248/248/0               |
| gw/models/auto           | 8     | 70/70/0                  | 0/0/0                   |
| gw/monitoring            | 14    | 112/112/0                | 0/0/0                   |
| gw/overview              | 6     | 112/112/0                | 0/0/0                   |
| gw/providers             | 38    | 371/371/0                | 0/0/0                   |
| gw/settings              | 88    | 1064/1064/0              | 559/559/0               |
| gw/webhooks              | 23    | 218/218/0                | 218/218/0               |
| **all**                  | 565   | 5411/5399/12             | 3595/3587/8             |

These 3 suites fail at base: no-bare-monospace.test.js (4/2/2), IntegrationsSection.r5-accounts.test.jsx (7/1/6) and MCPManagementSection.siem-off-controls.test.jsx (8/4/4).

- At the tip, no-bare-monospace and IntegrationsSection.r5-accounts fail exactly as at base, with the same test names.
- MCPManagementSection.siem-off-controls was among the files not run at the tip. Item e's implementer ran it in the shared tree and got the same 4 timeouts as at base (Owner/Admin cases, where the notice renders nothing).
- The new test files (GatewayAdminNotice, AdminNotice._, GatewayPageFrame._, RegistryTab.useServer, AddMCPServerDialog.registryPrefill, registryPrefill) are absent at base by design.
- No suite that ran at the tip had a load error or 0 tests. Among files run at both arms, no count drifted more than 10% below base.

**NEW failures (files run at both arms): EMPTY.**

## F3: Standalone walk: KNOWN LIMIT

Not run. Fewer than 30 minutes were left after F2. The Standalone component images are built on this VM with tag `e2esa`:

- futureagi/future-agi
- fi-collector
- agentcc-gateway
- code-executor. Its base `code-executor-base:v1.1.2` was built locally from futureagi/code-executor/Dockerfile.base; it is not published.

The frontend image and the standalone app were not built. Resume lines, from the repo root at 339a895b:

- `DOCKER_BUILDKIT=1 docker build -t futureagi/frontend:e2esa frontend && docker build --build-arg BASE_TAG=e2esa -t futureagi/frontend:e2esa -f e2e/stack/frontend/Dockerfile .`
- `bash -c '. bin/lib/build-local.sh; build_local_standalone_app e2esa'`. This is the last step of `bin/e2e build standalone`. This host's Docker needs the buildx plugin and BuildKit for the Go images.
- `E2E_STACK=standalone bin/e2e up`
- Walk at 1440 and 390, as a Member and as an Owner:
  - any config page (Providers, Settings): the notice line
  - MCP > Registry: one reason line; Use this server leads to the Servers add form filled in
  - Overview: the Endpoint row and Copy
  - Logs: the volume title

Save shots to docs/ux/fa/gw-journey-fix2/ and score each step on the lowest of the feedback, recovery, trust and efficiency axes.
