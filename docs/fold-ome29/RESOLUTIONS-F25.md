# OME-29 fold replayed onto F25: resolutions

The OME-29 fold was resolved and proven onto F10 (`5b5eeb77` → `d4d8e4d8`, branch `fa/f10-fold-ome29`;
see `RESOLUTIONS.md`). This replays the same 5 commits onto the FA line F25 (`3ce446cd`) with
`git cherry-pick 5b5eeb77..d4d8e4d8`. Picks 1, 2, 4 and 5 applied without conflicts. Pick 3,
"Make the folded prism approval-principal migration the hosted release boundary", conflicted in two
files. The resolution changes are in that pick, except the 0109 dependency line, which is in one
follow-up commit on top (see below).

## Root cause: two prism 0108 migrations

F25 and the OME-29 fold each add a prism migration numbered 0108, and both depend on
`0107_mcp_registration_host`:

| Side                     | Migration                          | Depends on                   |
| ------------------------ | ---------------------------------- | ---------------------------- |
| F25 (OME-30/OME-18 fold) | `0108_mcp_upstream_client_per_app` | `0107_mcp_registration_host` |
| OME-29 fold              | `0108_mcp_approval_principal`      | `0107_mcp_registration_host` |

A plain replay gives the prism graph two leaves. Django `migrate` refuses that, and so do
`agentcc/hosted_migrations.py` (the prism leaves must equal `[RELEASE_BOUNDARY]`) and
`test_bridge_release_boundary_is_single_disk_leaf`. So neither side's `RELEASE_BOUNDARY` value is
correct for F25's migration set on its own.

F25's 0108 can't move. Shipped work pins it by name: the update-safety remedy
(`docs/release/sql/0108_app_organization_fk_cascade.sql`, `deploy/update/remedy_0108.py`,
`docs/release/UPDATE-SAFETY-0108.md`), `agentcc/tests/test_upstream_client_fk_remedy_0108.py`,
`agentcc/tests/test_upstream_client_org_fk.py`, the first-body fixture
`agentcc/tests/data/prism_0108_first_body_431d16eb.py.txt`, and the hard-erase source census.

**Resolution: OME-29's migration becomes `0109_mcp_approval_principal`, and it depends on F25's
`0108_mcp_upstream_client_per_app`.** Its operations are unchanged: three `AddField`s on
`agentccmcpapproval` with a constant string `db_default`. They don't touch the upstream-client table
that F25's 0108 and its remedy work on. Read against the `AddField` branch of
`scripts/check_update_safety.py` (not run here), the operations look risk-free: constant
`db_default`, no index, no constraint, and not-null with a `db_default`. The approval table is not in
`deploy/update/high-volume-tables.json`. So 0109 should need no `UPDATE_SAFETY` declaration, as at
F10. The cloud run's `--django` gate confirms this.

Assumption: OME-29's `0108_mcp_approval_principal` was never applied to a persistent database. It
exists only on the fold branches (`df88e8cc` on the OME-29 line, `bd96a0ec` and its picks on the FA
fold branches). If a database did record it, the fallback is a merge migration instead of the rename.
**The OME-29 lane must adopt the 0109 name** (with the 0108 dependency) in its own line, or the next
fold collides again.

## Conflict 1: `futureagi/agentcc/hosted_migrations.py`

- F25: `RELEASE_BOUNDARY = ("prism", "0108_mcp_upstream_client_per_app")`.
- OME-29: `RELEASE_BOUNDARY = ("prism", "0108_mcp_approval_principal")`.
- Kept: `RELEASE_BOUNDARY = ("prism", "0109_mcp_approval_principal")`. That is the single prism leaf
  after the rename. Its forwards plan includes F25's 0108, so the hosted backfill phase still applies
  F25's migration, and the 0108 remedy still runs after it. The 0108 remedy and update-safety code
  ships unchanged from F25: none of it reads the prism leaf, and it names the F25 0108 migration
  directly.

## Conflict 2: `futureagi/tfc/tests/test_migration_bridge_offline.py`

- F25's `AFTER_BRIDGE` lists `("prism", "0108_mcp_upstream_client_per_app")`. OME-29 lists
  `("prism", "0108_mcp_approval_principal")` in the same place.
- Kept: both entries, F25's 0108 first and then `("prism", "0109_mcp_approval_principal")`, each
  with its comment. No entry was dropped.

## Required by the rename (outside the two conflicted files)

- `futureagi/agentcc/migrations/0108_mcp_approval_principal.py` is renamed with `git mv` to
  `0109_mcp_approval_principal.py`. Its dependency changes from `0107_mcp_registration_host` to
  `0108_mcp_upstream_client_per_app`. The body is otherwise byte-identical. The rename is in pick 3. The dependency line was left unstaged at `--continue` and lands in one follow-up commit on top
  of pick 5, "Make the approval-principal migration 0109 depend on prism 0108". Pick 3 alone still
  has two prism leaves, so the cloud run must test the tip, not pick 3.
- `futureagi/agentcc/tests/test_hosted_migrations.py`: F25's
  `test_release_boundary_is_the_per_app_upstream_client_migration` asserted
  `RELEASE_BOUNDARY == 0108_mcp_upstream_client_per_app`, which no longer holds. The case is kept and
  renamed to `test_release_boundary_installs_the_per_app_upstream_client_migration`. It now asserts
  that F25's 0108 is in the forwards plan of `RELEASE_BOUNDARY`. A new case,
  `test_release_boundary_is_the_approval_principal_migration`, pins the boundary to 0109 by name. The
  case count goes up by one. A per-name proof will show the old id gone and these two ids added.

## Not changed

- The F10 proof records (`docs/fold-ome29/RESOLUTIONS.md`, `PROOF.md`, the per-suite tables and
  `proof/`) still name `0108_mcp_approval_principal`. They are the record of the F10 run and stay as
  they were.
- `docs/release/UPDATE-SAFETY-0108.md` says the 0108 release "pins 0108" as `RELEASE_BOUNDARY`. That
  is true of the 0108 release it records. On this tip the boundary is 0109, and F25's 0108 sits below
  it. A rollback from this image to F25 would make the hosted phases refuse the unknown applied 0109
  and require applied-state review, the same behaviour the document describes for 0108.

## Merged from both lanes without a conflict (test first)

Both the fold and F25 changed these files since F10, and git merged them without a conflict:
`e2e/FLOWS.md`, `frontend/src/sections/gateway/mcp/MCPManagementSection.jsx`,
`MCPManagementSection.test.jsx`, `MCPManagementSection.turn-off.test.jsx` and
`api_contracts/openapi/swagger.json`. `e2e/FLOWS.md` has duplicate flow ids (AUTH-E2E-018 and
JRN-E2E-000/003/004/016/017/018). They are already duplicated at F25, so the fold did not cause them.
