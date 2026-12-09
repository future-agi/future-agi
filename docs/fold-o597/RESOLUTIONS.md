# OME-597 fold onto F13: conflict resolutions

Fold commit `f40f41c8171de4f8e86cf7258ad18c333ee44e92` (parent F13
`abe4cfdc0d09f2b0d3bf3b53fc743c30cf27d1bc`) is a three-way merge of the
OME-597 runner range (source `4233b06153c9d33dd0a24475e8b5ff4bdd5df23b`,
own commits after snapshot `a981c7716d5960b0848eb55689fb3421fd76d94e`).
Three files were left with conflict markers. All three are outside the
runner feature (RunSources, model_hub runner tests and fixtures, docs/ux).

Rule applied: keep F13's version unless a commit in the OME-597 range
(`subjects-o597.txt`, 78 subjects) carries an intended change to that exact
file. No subject in the range names the sidebar nav, the API keys entry, the
MCP management section, MCP clients or SIEM. Apart from the first subject,
`2d0f8c38d1a2 Sealed FA tree 31068b6a (snapshot for fixes)`, every subject is
about the Your code runner, the Agent Harness runner, the runner CI workflow
or the runner's walk and fix-round docs. The sealed snapshot carries the older
FA tree as the base for the fix rounds, which explains why the OME-597 side
of each hunk is the pre-F13 text. The source range's commits
(`a981c771..4233b061`) are not present in this repository, so this is read
from the subjects and the hunks, not from a path-limited `git log` of the
source range.

For each file, taking the F13 side of every conflict hunk yields a file that
is byte-identical to F13's file (checked with `cmp` against
`git show abe4cfdc:<path>`). The fold changes no other line in them, and it
changes no source file under `frontend/src/layouts/` or
`frontend/src/sections/gateway/`, so F13's tests still describe the merged
tree's behaviour.

| File                                                                                | F13 side                                                                                                                                                                                                     | OME-597 side                                                                  | Kept | Why                                                                                                                                                                                                                                                                                                                                                                         |
| ----------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------- | ---- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `frontend/src/layouts/dashboard/__tests__/__snapshots__/nav-baseline.test.jsx.snap` | The four nav baselines (mini and vertical, `/dashboard/develop` and `/dashboard/observe`) include the "API keys" entry linking to `/dashboard/keys`                                                          | Same four baselines without the "API keys" entry (the older snapshot tree)    | F13  | The only difference is the "API keys" entry. No range commit changes the nav, so the snapshot was not regenerated with `-u`. The merged tree keeps F13's nav source, and the nav-baseline test passes against F13's snapshot at the tip (see `docs/fold-o597/PROOF.md`).                                                                                                    |
| `frontend/src/sections/gateway/mcp/MCPManagementSection.clients-switch.test.jsx`    | Two assertions: `MCPClientsTab` is not mounted                                                                                                                                                               | `MCPClientsTab` is mounted                                                    | F13  | F13's behaviour comes from the OME-231 consent guard (`e7591c3b8c Open client grants only after a fresh enabled status` and the commits after it): the `MCPClientsTab` content does not mount while client OAuth is off or its status is unknown (the MCP clients tab itself can still be selected). The OME-597 side is the pre-guard expectation from the older snapshot. |
| `frontend/src/sections/gateway/mcp/MCPManagementSection.siem-off-controls.test.jsx` | Expects "No MCP clients connected" only when the status is known, otherwise "MCP client status could not be checked."; "Organization clients" is enabled only when the status is known and the user can edit | Always expects "No MCP clients connected"; enabled whenever the user can edit | F13  | Same OME-231 guard (`ff33bab34a Keep client grants closed during degraded status in the saved-controls matrix`, `158d0600c1 Use Try again for MCP client status checks`). The range carries no MCP change.                                                                                                                                                                  |
