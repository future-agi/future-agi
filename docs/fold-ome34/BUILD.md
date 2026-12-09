# OME-34 fold onto F10: build checks (step 2)

Run at the step-1 resolution `366841f4784326864b6e9bef04dee57dc83546cd` plus the build commit, in docker `node:22.18.0-bookworm`, using frontend dependencies from the frozen yarn lock (scripts disabled).

| check                                                                                   | result                                                                 |
| --------------------------------------------------------------------------------------- | ---------------------------------------------------------------------- |
| conflict-marker gate (`git grep -n '^<<<<<<< \|^>>>>>>> '` with the excluded pathspecs) | empty                                                                  |
| eslint, repo config, every frontend js/jsx file changed in 5b5eeb77..tip (227 files)    | 0 errors, 29 warnings                                                  |
| `vite build` (production; resolves every import)                                        | exit 0, built in 8m 2s, only chunk-size advisories                     |
| `e2e: node scripts/flow-catalog.mjs --check`                                            | `FLOWS.md is current.`                                                 |
| backend (agentcc-gateway Go, futureagi Python, fi-collector go.mod, e2e spec)           | byte-identical to F10 for every conflicted file, so nothing to rebuild |

The fold broke five places outside the conflicted files. The build commit fixes them:

| file                                                                           | change                                                              | why                                                                                                                                                                                                          |
| ------------------------------------------------------------------------------ | ------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `frontend/src/utils/errorUtils.js`                                             | export `GATEWAY_AUTHENTICATION_REMEDY`                              | The merged `keys/KeyManagementSection.jsx` imports it (F10's trusted gateway-auth text, used for the rotate result notes).                                                                                   |
| `frontend/src/sections/gateway/providers/hooks/useOrgConfig.js`                | `readAdmissionKeys` passes through `created_at` when it is a string | The merged admission key labels (OME-34 r11, `keyLabels.js`) tell same-named keys apart by creation date. F10's reader dropped the field. The org-mismatch guard and the id/name/status shape are unchanged. |
| `frontend/src/sections/gateway/providers/hooks/useOrgConfig.admission.test.js` | expects `created_at` in the read row                                | Follows the reader change. The test that never surfaces `key_hash` or `key_prefix` still holds.                                                                                                              |
| `frontend/src/sections/gateway/logs/RequestTable.r11.test.jsx`                 | adds 1 case                                                         | Covers the step-1 verifier fix in `RequestTable.jsx`: run metadata observed in logs combines with supplied metadata, and a run id given as a name is ignored.                                                |
| `frontend/src/sections/gateway/mcp/approvals/ApprovalsTab.r11.test.jsx`        | adds 1 parameterised case                                           | Covers the step-1 verifier fix in `ApprovalsTab.jsx`: the card never shows an opaque id as a key name, nor a name from a key list that failed to read.                                                       |

Reverted rather than committed:

- A verifier widened the `ConfirmDialog` `message` propType from string to node. No caller passes a node, so it stays as F10 has it.
- One verifier changed `mcp/approvals/useApprovals.js` so that an approval reply without a matching id and status throws. It also edited an existing case in `ApprovalsTab.decision.test.jsx` to match. That file had no conflict and the change is new behaviour, not a fold defect, so both files stay as the fold left them.

Checked and left alone: `budgets/admission/AdmissionPanelLoaded.r10.test.jsx` (OME-34, no conflict). A lane verifier ran it against a mid-resolution state and reported 4 failing viewer cases. At the step-1 commit the whole admission folder passes, 190/190. With OME-34's design, a viewer's panel reads the key list to name capped keys and stays quiet if the server refuses. F10's tests only forbid that read when nothing is listed or caps are off, and they still pass. Flagged for the lead as the one place where a viewer now issues a read that F10's UI did not.
