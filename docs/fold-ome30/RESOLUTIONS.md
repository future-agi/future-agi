# OME-30 fold onto F10: conflict resolutions

Base: F10 `5b5eeb7725af90117ea67b740633e98dbeb46fb3`. Fold commit: `9a4b366af532ed6768b040f4f223f6c023afdfdf`
(three-way merge of the OME-30 range up to `130132c98aca18ad899c7b6cdf1fda93158a42dd`). Four files were left
conflicted, all as content conflicts (no modify/delete). Each was resolved by keeping both sides; nothing was
dropped from either side.

| File | Kept | Why |
|---|---|---|
| `deploy/update/apply.py` | One import line naming both `executor_token` (F10) and `remedy_0108` (OME-30). | Both modules exist in the tree and both are used in `apply.py`: F10's executor token generation (`executor_token.decide`, `executor_token.weak`, ...) and OME-30's 0108 remedy stop line (`remedy_0108.operator_line`). Dropping either import breaks the module. |
| `futureagi/accounts/tests/hard_erase_source_sites.py` | F10's `test_automation_rule_destinations.py` assert-literal entry, followed by all seven OME-30 entries (agentcc 0108 migration template, the two FK test probes, the three `test_update_safety_0108.py` DDL fixtures, the 0108 release SQL). | The census dict must classify every SQL site in the merged tree; each side added sites the other does not have. The keys are disjoint (90 keys, 0 duplicates after the union), so no classification was changed or weakened. |
| `futureagi/accounts/tests/test_hard_erase_sql_source.py` | Both migration-route dispatch probes: `orgapikey_scope_history_dispatch` (F10) and `agentcc_upstream_client_fk_dispatch` (OME-30), OR-ed into the qualified set. | Both functions are defined in `test_hard_erase_migrations_flow.py` in the merged tree; each qualifies a different migration's executor dispatch, so the guard check stays as strict as on either side. |
| `e2e/FLOWS.md` | F10's wording ("return to Integrations", "links back to Integrations") for GW-E2E sign-in walk steps. | The file is generated. The spec in the merged tree (`e2e/flows/gateway/connectors/catalog-walk-signin.spec.ts:71,85`) says "Integrations", so this is what `yarn catalog` emits; the file is regenerated with `yarn catalog` in the proof step rather than hand-edited. |

## After the conflict commit

- `e2e/FLOWS.md` was regenerated with `yarn catalog` from the merged specs (commit `d8726b3801`). Outside the
  two marker hunks, the merged file still had seven Gateway walk steps that said "Connectors", while the merged
  specs say "Integrations". The regeneration changed only those seven lines, and `yarn catalog:check` passes
  at the tip. The file was not hand-edited.
- `deploy/tests/test_update_safety_gate.py::test_each_unsigned_ome18_review_fails_on_its_placeholder_reviewer`
  (commit `123568bdd6`). The signing commit `Classify nine PostgreSQL 0108 sources by exact digest` moved the
  nine unsigned OME-18 rows out of `deploy/update/clickhouse-change-reviews.json`, so the test looped over
  zero rows and its two refusal assertions never ran. The nine rows, as they stood before signing, are now a
  test fixture (`deploy/tests/data/unsigned_ome18_reviews.json`). The test asserts the fixture holds exactly
  the nine `UNSIGNED_OME18_REVIEWS` paths and runs both refusals on each row. The shipping registry is
  unchanged. Negative control: marking one fixture row as signed by a real reviewer makes the test fail.

## Not changed here (needs a lead ruling)

- Forwarded-link warning in hosted connect (`futureagi/agentcc/views/hosted_connect.py`, `_forwarding_warning`).
  FINAL (`745fb5f2`) and F10 show "Check before you continue. ... If someone sent you this link, close this
  page: continuing would connect your account to their user, not yours." on the start page, and the waiting
  (continue) page also says "close this page". FINAL's test
  `test_the_continue_page_shows_the_forwarding_warning` pins that. OME-30 commit `9a0e4a4c43de` ("keep the
  forwarded-link warning on the start page only and pin it there") shortens the start-page text to "Only
  continue if you started this from <app>. If someone sent you this link, close this page." It removes the
  waiting-page warning and replaces the FINAL test with one asserting the warning is absent there. Git merged
  this cleanly (no conflict); this fold carries OME-30's version. Under the fold rules F10 wins on consent
  behaviour shipped in FINAL, but this is also OME-30's own reviewed page design, so it is left for the lead
  to decide. Next step if F10 should win: restore the FINAL sentence in `_forwarding_warning`, add the
  warning back to the waiting page, restore `test_the_continue_page_shows_the_forwarding_warning`, adapt
  the OME-30 tests that assert the new text, and rerun `agentcc/tests/test_hosted_connect_*.py`.
