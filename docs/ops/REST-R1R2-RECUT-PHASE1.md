# REST connectors rounds 1 + 2, re-cut onto FINAL+1 + catalog UX r5: Phase 1

Branch `lane/gateway-connectors-2197/rest-connectors-r3`, fast-forward from the snapshot
`b6dd1a22` ("snapshot: FINAL+1 f5c26ec8 + catalog UX r5", tree 568a8fd2) to the Phase-1 tip `2934834a`.

## What was taken

Source: `lane/gateway-connectors-2197/rest-connectors-on-fold-r2` @ `50522d3b`, base `26a5adb5`.
The 69 commits of `26a5adb5..50522d3b` were exported with `git format-patch` and applied with `git am -3`
(original authors kept, committer Future AGI <oss@futureagi.com>, no trailers):

- Taken: 65 commits (every commit of `26a5adb5..d68c2df5` that changes a file).
- Skipped: `50522d3b` (walk evidence, docs/ux/\*\* only), and `cc6d14ea`, `726801dc`, `9989d8d1`
  (catalog regeneration commits whose tree equals their parent's: empty patches).

## Resolved hunks

One patch conflicted: `260cb871` "Keep an approval's fingerprint and IDs in a collapsed Details row ..." (new `e3d91051`).
FINAL+1's approval card (D4) already keeps the fingerprint and IDs off the card and out of the decision dialog,
behind Copy reference, and its tests pin that; the round's collapsed Details row would put them back in both.
Kept both behaviours where they do not contradict:

- `frontend/src/sections/gateway/components/ConfirmDialog.jsx:19-22,35-36`: FINAL+1's comment, `showClose = true`
  default and outlined Cancel kept; the round's `children` slot (comment, prop, render, propType) added.
- `frontend/src/sections/gateway/mcp/approvals/ApprovalsTab.jsx:47-52,213-215`: FINAL+1's card (renderCard, expired group,
  principal label, Copy reference, `Approve tool call?` / `Deny tool call?` titles and messages) kept; the round's
  "The gateway keeps a fingerprint of this call's arguments, not the arguments themselves." line added to the card;
  the round's ApprovalDetails row not rendered (D4).
- `frontend/src/sections/gateway/mcp/approvals/ApprovalsTab.details.test.jsx` (whole file, added by the round's test commit):
  rewritten in the resolving commit to the resolved behaviour (no-arguments line on the card, IDs behind Copy reference,
  the deny dialog `Deny tool call?` names the tool and shows no ID).

Two other patch-ids differ only in context: `7426b67a` (hunk context) and `0f2e7589` (a reflow of the disabled Connect
button that FINAL+1 already had).

## Catalog

Records changed (four new apps). The round's generator was run once at the replay tip
(`go run ./cmd/agentcc-catalog build --django-copy ../futureagi/agentcc/connector_catalog/catalog.json`):
it changed nothing, so no build commit was needed. `check` and `check --sources-only` exit 0, a second build is clean,
and the Django copy is byte-equal. Blob ids at `2934834a`: `agentcc-gateway/catalog/connectors/dist/catalog.json` =
`futureagi/agentcc/connector_catalog/catalog.json` = `d4aa79f7d165e97d66d734e15940acb95ac83c41` (snapshot: `5eb5961c`).

## Gates

| gate                                                                                                                                                                                                                | snapshot b6dd1a22                                   | tip 2934834a                              | PASS_TO_FAIL                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------- | ----------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| (a) Go gateway suite, -race (gcc, golang:1.26.10), loopback Redis, own TEST_REDIS_DB per run; internal/server in 13/14 name shards; TestSpendGuardLaunchEnvelopeParity and TestCAT2PlanDispatchMatrix without -race | 69,200 ids: 69,109 pass, 33 fail, 58 skip           | 69,431 ids: 69,344 pass, 29 fail, 58 skip | full run: 2 (`internal/server::TestCAT2PlanDispatchMatrix` and its cell `source=request/on=false/primary=openrouter/openai/gpt-5.4-mini/runner=openrouter/google/gemini-3.5-flash/req=openai/gpt-5.4-mini/key=explicit-empty/inherited=google/gemini-3.5-flash/stream=false/fail=true/declared=openai/gpt-5.4-mini`, host load 75-105); both pass in an isolated rerun at the tip (TestCAT2PlanDispatchMatrix and all its cells pass). After the rerun: 0 |
| (b) Public-test oracle (68 files; 3 skipped per EXCLUDE.txt; each copied byte-identical, cmp OK, run alone)                                                                                                         | 639 pass, 101 fail, 1 skip; 34 files do not compile | identical per file                        | 0 (per file below)                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| (c) Django pytest: test_connector_catalog*.py, test_mcp_credential*.py, test_contract_mcp.py                                                                                                                        | 994: 993 pass, 1 fail                               | 1,092: 1,091 pass, 1 fail                 | 0 (the same pre-existing failure on both: test_mcp_credential_placement_vectors.py::test_the_django_copy_is_read_as_the_gateway_reads_its_catalog)                                                                                                                                                                                                                                                                                                        |
| (c) vitest src/sections/gateway/{connectors,components,mcp,providers}                                                                                                                                               | 2,777 pass                                          | 2,835 pass                                | 0                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| (d) gitleaks, git mode, b6dd1a22..2934834a                                                                                                                                                                          | -                                                   | 65 commits, 0 findings                    | -                                                                                                                                                                                                                                                                                                                                                                                                                                                         |

Oracle per file (snapshot pass/fail, tip pass/fail; CE = does not compile on either side): every file has the same
pass/fail/skip/compile result on both sides; 0 tests pass at the snapshot and fail at the tip. Files run:

- `agentcc-gateway/cmd/agentcc/org_ipacl_test.go`: 0/8, 0/8, P2F 0
- `agentcc-gateway/internal/a2a/server_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/anthropicfmt/errors_test.go`: 17/0, 17/0, P2F 0
- `agentcc-gateway/internal/async/cancel_ownership_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/async/store_test.go`: 9/0, 9/0, P2F 0
- `agentcc-gateway/internal/async/worker_timeout_completion_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/config/config_test.go`: 70/2, 70/2, P2F 0
- `agentcc-gateway/internal/config/provider_presets_test.go`: 16/0, 16/0, P2F 0
- `agentcc-gateway/internal/guardrails/adapter_policy_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/guardrails/block_keeps_usage_test.go`: 0/1, 0/1, P2F 0
- `agentcc-gateway/internal/guardrails/engine_test.go`: 37/1, 37/1, P2F 0
- `agentcc-gateway/internal/guardrails/execution_contract_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/guardrails/external/crowdstrike_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/guardrails/external/envelope_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/guardrails/external/external_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/guardrails/futureagi/futureagi_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/guardrails/futureagi/result_groups_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/guardrails/futureagi/single_template_api_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/guardrails/injection/injection_test.go`: 19/0, 19/0, P2F 0
- `agentcc-gateway/internal/guardrails/org_settings_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/guardrails/trajectory_pipeline_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/guardrails/webhook/webhook_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/guardrails/webhook_verdict_keys_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/mcp/server_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/middleware/auth_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/middleware/auth_vendor_keys_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/middleware/cors_test.go`: 8/0, 8/0, P2F 0
- `agentcc-gateway/internal/models/decision_test.go`: 59/1, 59/1, P2F 0
- `agentcc-gateway/internal/models/errors_test.go`: 11/0, 11/0, P2F 0
- `agentcc-gateway/internal/payloads/payloads_test.go`: 7/1, 7/1, P2F 0
- `agentcc-gateway/internal/pipeline/engine_test.go`: 9/0, 9/0, P2F 0
- `agentcc-gateway/internal/pipeline/post_priority_test.go`: 1/1, 1/1, P2F 0
- `agentcc-gateway/internal/plugins/budget/catalogue_cost_test.go`: 3/0, 3/0, P2F 0
- `agentcc-gateway/internal/plugins/cost/cost_test.go`: 47/7, 47/7, P2F 0
- `agentcc-gateway/internal/plugins/logging/logging_test.go`: 44/0, 44/0, P2F 0
- `agentcc-gateway/internal/plugins/otel/bodies_test.go`: 26/2, 26/2, P2F 0
- `agentcc-gateway/internal/plugins/otel/otel_test.go`: 43/1, 43/1, P2F 0
- `agentcc-gateway/internal/providers/gemini/translate_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/routing/adaptive_fastfail_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/routing/adaptive_router_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/routing/failover_budget_test.go`: 21/0, 21/0, P2F 0
- `agentcc-gateway/internal/server/a2a_client_ip_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/server/adaptive_routing_test.go`: 5/1, 5/1, P2F 0
- `agentcc-gateway/internal/server/client_ip_routes_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/server/completion_health_test.go`: 16/4, 16/4, P2F 0
- `agentcc-gateway/internal/server/guardrail_routes_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/server/handlers_anthropic_timeout_test.go`: 17/3, 17/3, P2F 0
- `agentcc-gateway/internal/server/handlers_async_caller_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/server/handlers_async_network_test.go`: 2/21, 2/21, P2F 0
- `agentcc-gateway/internal/server/handlers_async_ownership_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/server/handlers_decision_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/server/keyauth_routes_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/server/mirror_reload_test.go`: 0/1, 0/1, P2F 0
- `agentcc-gateway/internal/server/org_breaker_test.go`: 0/6, 0/6, P2F 0
- `agentcc-gateway/internal/server/org_failover_breaker_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/server/org_model_prefix_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/server/pipeline_client_ip_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/server/pipeline_coverage_test.go`: 0/2, 0/2, P2F 0
- `agentcc-gateway/internal/server/provider_failover_test.go`: 9/22, 9/22, P2F 0
- `agentcc-gateway/internal/server/provider_health_test.go`: 7/5, 7/5, P2F 0
- `agentcc-gateway/internal/server/server_test.go`: 73/7, 73/7, P2F 0
- `agentcc-gateway/internal/server/speech_guardrails_eval_identity_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/server/speech_guardrails_readiness_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/server/speech_guardrails_revision_test.go`: CE, CE, P2F 0
- `agentcc-gateway/internal/server/speech_guardrails_test.go`: 35/0, 35/0, P2F 0
- `agentcc-gateway/internal/server/telnyx_test.go`: 0/4, 0/4, P2F 0
- `agentcc-gateway/internal/translation/anthropic/error_test.go`: 15/0, 15/0, P2F 0
- `agentcc-gateway/internal/video/store_test.go`: 13/0, 13/0, P2F 0

## Commit map (source -> new, by patch-id)

| source     | new        | patch-id | subject                                                                                                                                                                                                                                                                                                          |
| ---------- | ---------- | -------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| aa69196aef | dda9ecc206 | same     | test(catalog): pin the REST runtime's per-connection vendor host and HTTP Basic forms                                                                                                                                                                                                                            |
| eeca10383b | 81bbcbdf6e | same     | feat(catalog): manifest declares a rest provider's Basic user and role and holds its host selector under the app's domains                                                                                                                                                                                       |
| 02144f182a | 2f8d127632 | same     | feat(catalog): REST runtime sends a connection to its own vendor host and assembles HTTP Basic                                                                                                                                                                                                                   |
| bf9a641c92 | 19aadcf098 | same     | feat(catalog): ActiveCampaign connector over its REST API                                                                                                                                                                                                                                                        |
| bc00303b45 | a87c267e9e | same     | feat(catalog): Mailgun connector over its REST API                                                                                                                                                                                                                                                               |
| 7d32c5dca9 | 9167cde80a | same     | feat(catalog): Mailjet connector over its REST API                                                                                                                                                                                                                                                               |
| 8111c6b921 | dba2cd587c | same     | test(catalog): ActiveCampaign is no longer a skipped MCP OAuth app now that it is a REST connector                                                                                                                                                                                                               |
| 0c3d50693b | b0969805cd | same     | Test REST providers that take a customer host or HTTP Basic                                                                                                                                                                                                                                                      |
| c0a6d4ac4a | c26a48f6d1 | same     | Serve REST providers that take a customer host or HTTP Basic                                                                                                                                                                                                                                                     |
| 74e0d6bfcd | 88ce6c0745 | same     | test(catalog): list ActiveCampaign, Mailgun and Mailjet as coming soon on the site until the connectors runtime is configured                                                                                                                                                                                    |
| ff2f487bfa | 5cd5d2b9da | same     | test(catalog): the redirect pin names a reachable second host, so following the redirect would deliver the credential                                                                                                                                                                                            |
| 8681d56b75 | dc7e50d7f3 | same     | test(catalog): Shopify's Admin GraphQL connector takes the shop's own host, runs queries and mutations through separate tools, and refuses a document of the wrong operation type                                                                                                                                |
| 98d8abf616 | 21e7815aa5 | same     | feat(catalog): Shopify connector over the Admin GraphQL API with a query tool, a mutation tool and the shop's own host                                                                                                                                                                                           |
| c4393b7d53 | 74b4289bea | same     | build(catalog): regenerate the catalog bundle and the Django copy with Shopify                                                                                                                                                                                                                                   |
| e2353c19fd | 5f5ca9e7cf | same     | test(catalog): the GraphQL check covers escaped quotes in strings and block strings, documents of two operations, and the posture boundary of a mutation tool                                                                                                                                                    |
| b57ee548af | 6a564472c5 | same     | test(catalog): a REST tool may send a form body, and Mailgun's send_message asks before it sends a form with one key per recipient                                                                                                                                                                               |
| 151a6bc9ff | 9c1672126b | same     | feat(catalog): REST tools send form bodies, with repeated keys for a list and the spec's own words for a boolean                                                                                                                                                                                                 |
| b7db57d7ea | 5131d4bf02 | same     | feat(catalog): Mailgun sends an email with send_message, which asks before it sends                                                                                                                                                                                                                              |
| df701cbd2f | 4eef285a24 | same     | Test that an API-key REST app is admitted by its shared credential                                                                                                                                                                                                                                               |
| 3f1a94f17c | 8e5b8e1add | same     | Admit an API-key REST app by its shared credential                                                                                                                                                                                                                                                               |
| b73426f0b7 | abff9fb176 | same     | Test that the connect drawer asks for every credential part an app declares                                                                                                                                                                                                                                      |
| 464294208e | 264a1a44b4 | same     | Ask for every credential part an app declares in the connect drawer                                                                                                                                                                                                                                              |
| 6f431022dc | 2bf5a87977 | same     | Drop an unused constant from the credential parts drawer test                                                                                                                                                                                                                                                    |
| 00346e4c1c | 0d6109f57e | same     | Test that a host selector may label each of its hosts in words                                                                                                                                                                                                                                                   |
| c8f2bd2d07 | da37eea280 | same     | Let a host selector label its hosts, and label Mailgun's regions US and EU                                                                                                                                                                                                                                       |
| 822198aa72 | df63dc432d | same     | Bump the Mailgun record's version for its region labels                                                                                                                                                                                                                                                          |
| 2282b703d9 | 15a7ef3dab | same     | Test that the catalog card carries a host selector's host labels                                                                                                                                                                                                                                                 |
| fbca730e10 | e916557687 | same     | Carry a host selector's host labels on the catalog card                                                                                                                                                                                                                                                          |
| d92e6a4ff5 | e863accae7 | same     | Test that the connect drawer reads a labelled host as its label with the host                                                                                                                                                                                                                                    |
| 37709f64a7 | f0fe8db829 | same     | Show a labelled host in the connect drawer as its label with the host                                                                                                                                                                                                                                            |
| 654fedbb1f | e5f01397f2 | same     | Test that a shared API-key app is admitted with the key pushed for its server                                                                                                                                                                                                                                    |
| c0ea6bcf43 | ff13bcb0a1 | same     | Admit a shared API-key app by the key pushed for its server                                                                                                                                                                                                                                                      |
| 8c4a26d0d9 | e95b2c2d0d | same     | Test that the probe runs a REST provider's declared verify tool and refuses a key the vendor refuses                                                                                                                                                                                                             |
| 4e0b033b8e | e196b6c32a | same     | Test that a REST provider's key is checked at add and a refused key stores and pushes nothing                                                                                                                                                                                                                    |
| 833c8d06f0 | 78a9beccba | same     | Check a REST provider's key at add: the probe runs its declared read-only verify tool and a vendor 401 or 403 refuses the key                                                                                                                                                                                    |
| 22e7ba9884 | 08967d8ab1 | same     | Test that the probe checks a REST provider's key on the 2026 era, where a tool call must name its tool                                                                                                                                                                                                           |
| 6a394b8ce9 | df3aa1badf | same     | Send the tool's name with the probe's 2026-era tool call so a REST provider's key is checked on that era                                                                                                                                                                                                         |
| 679684091d | 35f896dbab | same     | build(catalog): regenerate the catalog bundle and the Django copy                                                                                                                                                                                                                                                |
| a0c8ec603d | 8d8a475ae6 | same     | test(mcp): the dispatch census names the REST runtime's one Basic Authorization assembly                                                                                                                                                                                                                         |
| 31e1d0fe90 | da9566e273 | same     | test(catalog): the host-label card test configures the connectors runtime a REST provider needs                                                                                                                                                                                                                  |
| e4b61be21a | aae09fdd85 | same     | Test that a refused key stays on the connect drawer's key fields for an app with a customer part or a two-part key                                                                                                                                                                                               |
| 945c616a2b | a1582ee79e | same     | Keep a refused key on the connect drawer's key fields for an app with a customer part or a two-part key, instead of the page's error screen                                                                                                                                                                      |
| 4ee14b5f5d | 0e6b5b180d | same     | Test that the probe takes a credential's second part in auth.parts, holds it to the push's rules and the provider's record, and checks a Mailjet pair with the runtime's HTTP Basic and its verify tool                                                                                                          |
| 704466de9b | af2a999d0f | same     | Take a credential's other secret parts in the probe's auth.parts, checked by the rules the pool places a pushed credential by and against the provider's record, and send every part to the URL's origin, so a Mailjet pair is combined as HTTP Basic by the connectors runtime and checked with its verify tool |
| 659f720769 | cbdcb2958c | same     | Test that a Mailjet pair is checked at add with the provider's record named, and a pair the vendor refuses stores and pushes nothing                                                                                                                                                                             |
| 75fc54c448 | 0afcf1c44a | same     | Name a REST provider's record to the probe for a key of several parts too, so a Mailjet pair is checked with its verify tool at add                                                                                                                                                                              |
| e46b9f933d | df921ddfd4 | same     | Test that Shopify's read-only query tool runs without an approval and its mutation tool asks                                                                                                                                                                                                                     |
| b3e9d0153b | 05c60e6dd1 | same     | Run Shopify's read-only GraphQL query with no approval, while a mutation still asks                                                                                                                                                                                                                              |
| ad464e53fc | 209ec92bd6 | same     | Test that a verify tool may take fixed arguments and that Shopify checks a key with a read-only shop query                                                                                                                                                                                                       |
| fb395bd184 | 02d2036941 | same     | Check a Shopify key at add with a read-only { shop { name } } query at the chosen shop host                                                                                                                                                                                                                      |
| 98673b6eb3 | 71c31b4ce5 | same     | Test that the connect drawer asks for an account or shop host as a typed address under the vendor's domain, Mailgun's region as Region with US and EU, and names the host it connected to                                                                                                                        |
| 7426b67a9d | 5c8b9c5a70 | DIFF     | Ask for an account or shop host as a typed address under the vendor's domain, checked as it is typed, and Mailgun's region as Region with US and EU; a host selector declares its host match and an example, and the connected drawer names the host                                                             |
| 7405029fb6 | 9c96043949 | same     | Test that the connect drawer keeps Connect off until the key and every secret part are filled, whatever order the fields are filled in                                                                                                                                                                           |
| e90ca208fd | a0f4a0339c | same     | Keep Connect off until the key and every secret part of a two-part key are filled, tracking only whether each field holds anything                                                                                                                                                                               |
| f3c6d7b9f3 | ec4342f48b | same     | Test that an approval card and its decision dialog keep the fingerprint and IDs in a collapsed Details row that wraps                                                                                                                                                                                            |
| 260cb871ce | e3d9105131 | DIFF     | Keep an approval's fingerprint and IDs in a collapsed Details row that wraps, on the card and in the decision dialog, and say the gateway keeps no arguments                                                                                                                                                     |
| 16fa8a1ae3 | fa40269de3 | same     | Test that Try a tool heads a list tool's result with its count and run time, tables the items and keeps the JSON behind View JSON                                                                                                                                                                                |
| fcbec7d222 | b3d1563004 | same     | Head a Try a tool result with the tool's name, and show a list tool's answer as its item count and a small table with the JSON behind View JSON                                                                                                                                                                  |
| 098e11dbc9 | 5f6f5f80d6 | same     | Test that an app with no bundled logo shows initials that tell Mailgun from Mailjet, on a tile tinted by the app's id                                                                                                                                                                                            |
| ddba90f3be | 3f6a663886 | same     | Give an app with no bundled logo initials from its second syllable or CamelCase parts, on a tile tinted by its id, so Mailgun and Mailjet read MG and MJ                                                                                                                                                         |
| e817097fce | e7abf8fcd9 | same     | Test that an app's drawer reads Not connected after a disconnect in this session and says the stored key was deleted                                                                                                                                                                                             |
| 0f2e7589e7 | 461c9499b9 | DIFF     | Show a grey Not connected chip in an app's drawer after a disconnect in this session, with a line that the stored key was deleted                                                                                                                                                                                |
| 81cf210cd7 | 27aba1b545 | same     | build(catalog): regenerate the catalog bundle and the Django copy with Shopify's read-only query, verify arguments and host match, ActiveCampaign's host match and Mailgun's Region                                                                                                                              |
| d05337b868 | 5cecc1b94b | same     | Test that Connect stays on after a refused key or pair is put back in its fields, also when the key was sent with Enter, for a region the record names as an exact choice                                                                                                                                        |
| d68c2df5f2 | 2934834a3e | same     | Keep Connect on after a refused key or pair is put back in its fields, whichever field the form was sent from                                                                                                                                                                                                    |

## Product file list (b6dd1a22..2934834a)

339 generated docs under `agentcc-gateway/catalog/connectors/dist/emit/docs/apps/*.md` (one changed line each) plus:

- `agentcc-gateway/catalog/connectors/apps/activecampaign/app.yaml`
- `agentcc-gateway/catalog/connectors/apps/activecampaign/providers/futureagi-rest.yaml`
- `agentcc-gateway/catalog/connectors/apps/activecampaign/providers/futureagi-rest/fixtures/spec/activecampaign-v3.json.gz`
- `agentcc-gateway/catalog/connectors/apps/activecampaign/providers/futureagi-rest/tools.generated.json`
- `agentcc-gateway/catalog/connectors/apps/activecampaign/providers/futureagi-rest/tools.yaml`
- `agentcc-gateway/catalog/connectors/apps/mailgun/app.yaml`
- `agentcc-gateway/catalog/connectors/apps/mailgun/providers/futureagi-rest.yaml`
- `agentcc-gateway/catalog/connectors/apps/mailgun/providers/futureagi-rest/fixtures/spec/mailgun-v3.openapi.yaml.gz`
- `agentcc-gateway/catalog/connectors/apps/mailgun/providers/futureagi-rest/tools.generated.json`
- `agentcc-gateway/catalog/connectors/apps/mailgun/providers/futureagi-rest/tools.yaml`
- `agentcc-gateway/catalog/connectors/apps/mailjet/app.yaml`
- `agentcc-gateway/catalog/connectors/apps/mailjet/providers/futureagi-rest.yaml`
- `agentcc-gateway/catalog/connectors/apps/mailjet/providers/futureagi-rest/fixtures/spec/openapi-mailjet.yaml.gz`
- `agentcc-gateway/catalog/connectors/apps/mailjet/providers/futureagi-rest/tools.generated.json`
- `agentcc-gateway/catalog/connectors/apps/mailjet/providers/futureagi-rest/tools.yaml`
- `agentcc-gateway/catalog/connectors/apps/shopify/app.yaml`
- `agentcc-gateway/catalog/connectors/apps/shopify/providers/futureagi-rest.yaml`
- `agentcc-gateway/catalog/connectors/apps/shopify/providers/futureagi-rest/fixtures/spec/shopify-admin-graphql-2026-10.json.gz`
- `agentcc-gateway/catalog/connectors/apps/shopify/providers/futureagi-rest/tools.generated.json`
- `agentcc-gateway/catalog/connectors/apps/shopify/providers/futureagi-rest/tools.yaml`
- `agentcc-gateway/catalog/connectors/dist/README.md`
- `agentcc-gateway/catalog/connectors/dist/catalog.json`
- `agentcc-gateway/catalog/connectors/dist/emit/ee-apps-v2.json`
- `agentcc-gateway/catalog/connectors/dist/emit/ee-apps.json`
- `agentcc-gateway/catalog/connectors/dist/emit/ee-settings.json`
- `agentcc-gateway/catalog/connectors/dist/emit/gateway-servers.json`
- `agentcc-gateway/catalog/connectors/dist/emit/oss-registry.json`
- `agentcc-gateway/catalog/connectors/schema/connector-manifest.v1.json`
- `agentcc-gateway/internal/connectorcatalog/emit/oss_wave1_test.go`
- `agentcc-gateway/internal/connectorcatalog/emit/oss_wave6_test.go`
- `agentcc-gateway/internal/connectorcatalog/manifest/catalog.go`
- `agentcc-gateway/internal/connectorcatalog/manifest/defs.go`
- `agentcc-gateway/internal/connectorcatalog/manifest/host_labels_test.go`
- `agentcc-gateway/internal/connectorcatalog/manifest/host_match_test.go`
- `agentcc-gateway/internal/connectorcatalog/manifest/l1.go`
- `agentcc-gateway/internal/connectorcatalog/manifest/l1_test.go`
- `agentcc-gateway/internal/connectorcatalog/manifest/rest_host_basic_test.go`
- `agentcc-gateway/internal/connectorcatalog/manifest/rules_provider.go`
- `agentcc-gateway/internal/connectorcatalog/manifest/types_provider.go`
- `agentcc-gateway/internal/connectorcatalog/manifest/verify_arguments.go`
- `agentcc-gateway/internal/connectorcatalog/manifest/verify_arguments_test.go`
- `agentcc-gateway/internal/connectorcatalog/restmcp/app.go`
- `agentcc-gateway/internal/connectorcatalog/restmcp/credential.go`
- `agentcc-gateway/internal/connectorcatalog/restmcp/form.go`
- `agentcc-gateway/internal/connectorcatalog/restmcp/form_body_test.go`
- `agentcc-gateway/internal/connectorcatalog/restmcp/graphql.go`
- `agentcc-gateway/internal/connectorcatalog/restmcp/host.go`
- `agentcc-gateway/internal/connectorcatalog/restmcp/host_basic_test.go`
- `agentcc-gateway/internal/connectorcatalog/restmcp/mailgun_send_test.go`
- `agentcc-gateway/internal/connectorcatalog/restmcp/request.go`
- `agentcc-gateway/internal/connectorcatalog/restmcp/schema.go`
- `agentcc-gateway/internal/connectorcatalog/restmcp/server.go`
- `agentcc-gateway/internal/connectorcatalog/restmcp/shopify_graphql_test.go`
- `agentcc-gateway/internal/connectorcatalog/restmcp/vendor.go`
- `agentcc-gateway/internal/contracts/generated/gateway_admin.go`
- `agentcc-gateway/internal/mcp/client_admission.go`
- `agentcc-gateway/internal/mcp/credtemplate/catalogparts/catalogparts.go`
- `agentcc-gateway/internal/mcp/credtemplate/catalogparts/catalogparts_test.go`
- `agentcc-gateway/internal/mcp/credtemplate/catalogparts/verify_tool_test.go`
- `agentcc-gateway/internal/mcp/mailgun_send_approval_test.go`
- `agentcc-gateway/internal/mcp/probe.go`
- `agentcc-gateway/internal/mcp/probe_credential_parts_test.go`
- `agentcc-gateway/internal/mcp/probe_verify_arguments.go`
- `agentcc-gateway/internal/mcp/probe_verify_arguments_test.go`
- `agentcc-gateway/internal/mcp/probe_verify_tool_test.go`
- `agentcc-gateway/internal/mcp/shopify_query_approval_test.go`
- `agentcc-gateway/internal/mcp/tenancy/admission.go`
- `agentcc-gateway/internal/mcp/tenancy/admission_apikey_secret_test.go`
- `agentcc-gateway/internal/mcp/testdata/k2_dispatch_census.json`
- `agentcc-gateway/internal/mcp/vendors/client_admission.go`
- `agentcc-gateway/internal/mcp/vendors/client_admission_apikey_test.go`
- `agentcc-gateway/internal/mcp/vendors/client_admission_test.go`
- `api_contracts/gateway/agentcc-admin.schema.json`
- `frontend/src/sections/gateway/components/ConfirmDialog.jsx`
- `frontend/src/sections/gateway/components/frame/LogoMark.jsx`
- `frontend/src/sections/gateway/connectors/__tests__/AppLogo.initials.test.jsx`
- `frontend/src/sections/gateway/connectors/__tests__/IntegrationsSection.catalog-repairs.test.jsx`
- `frontend/src/sections/gateway/connectors/__tests__/IntegrationsSection.connect.test.jsx`
- `frontend/src/sections/gateway/connectors/__tests__/IntegrationsSection.credential-parts.test.jsx`
- `frontend/src/sections/gateway/connectors/__tests__/IntegrationsSection.disconnected-state.test.jsx`
- `frontend/src/sections/gateway/connectors/__tests__/IntegrationsSection.mcp-turn-on.test.jsx`
- `frontend/src/sections/gateway/connectors/__tests__/IntegrationsSection.oauth-config.test.jsx`
- `frontend/src/sections/gateway/connectors/__tests__/IntegrationsSection.refused-key-parts.test.jsx`
- `frontend/src/sections/gateway/connectors/__tests__/connect-request.parts.test.js`
- `frontend/src/sections/gateway/connectors/components/AppDetailDrawer.jsx`
- `frontend/src/sections/gateway/connectors/components/AppLogo.jsx`
- `frontend/src/sections/gateway/connectors/components/ConnectForm.jsx`
- `frontend/src/sections/gateway/connectors/components/TryTool.jsx`
- `frontend/src/sections/gateway/connectors/components/TryTool.list-result.test.jsx`
- `frontend/src/sections/gateway/connectors/components/__tests__/AppDetailDrawer.w07-connect-off.test.jsx`
- `frontend/src/sections/gateway/connectors/components/chips.jsx`
- `frontend/src/sections/gateway/connectors/connect-request.js`
- `frontend/src/sections/gateway/connectors/tool-form.js`
- `frontend/src/sections/gateway/mcp/approvals/ApprovalsTab.details.test.jsx`
- `frontend/src/sections/gateway/mcp/approvals/ApprovalsTab.jsx`
- `futureagi/agentcc/connector_catalog/catalog.json`
- `futureagi/agentcc/contracts/gateway_admin.py`
- `futureagi/agentcc/services/connector_catalog.py`
- `futureagi/agentcc/services/mcp_credential_placement.py`
- `futureagi/agentcc/services/mcp_credentials.py`
- `futureagi/agentcc/tests/test_connector_catalog.py`
- `futureagi/agentcc/tests/test_connector_catalog_host_labels.py`
- `futureagi/agentcc/tests/test_connector_catalog_host_match.py`
- `futureagi/agentcc/tests/test_connector_catalog_rest_host_basic.py`
- `futureagi/agentcc/tests/test_connector_catalog_rest_verify.py`
- `futureagi/agentcc/views/connector_catalog.py`
- `scripts/connector-gen/README.md`
- `scripts/connector-gen/rest/restgen/annotate.py`
- `scripts/connector-gen/rest/restgen/build.py`
- `scripts/connector-gen/rest/restgen/model.py`
- `scripts/connector-gen/rest/restgen/openapi3.py`
- `scripts/connector-gen/rest/restgen/overlay.py`
- `scripts/connector-gen/rest/tests/test_annotations.py`
- `scripts/connector-gen/rest/tests/test_form_body.py`
- `scripts/connector-gen/rest/tests/test_refusals.py`

### Scope note

The round's own commits change these gateway files outside the task's literal list (restmcp, probe.go, catalogparts,
the manifest types, rules_provider.go, catalog records/dist and their tests). They were kept because the task takes every
product commit of the range, and the replay touches exactly the source range's file set:
`internal/connectorcatalog/manifest/{catalog.go,defs.go,l1.go,verify_arguments.go}`,
`internal/contracts/generated/gateway_admin.go`, `internal/mcp/client_admission.go`,
`internal/mcp/probe_verify_arguments.go`, `internal/mcp/tenancy/admission.go`, `internal/mcp/vendors/client_admission.go`,
`internal/mcp/testdata/k2_dispatch_census.json`, and tests under `internal/connectorcatalog/emit`, `internal/mcp`,
`internal/mcp/tenancy`, `internal/mcp/vendors`.
No new external URL is added in product code by the replay beyond vendor hosts and docs links in the four catalog records.
