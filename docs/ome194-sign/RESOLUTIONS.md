# OME-194 signing: replay resolutions

Branch `fa/final8-sign`, created from FA FINAL candidate F7 `158d0600c1c86b5d432725fad7c3a31c8637274a`.
The 8 commits `745fb5f2..f50dfcbf` of `ome-194/update-safety` were replayed in order with `git cherry-pick`, each with its own message:

| #   | source     | replayed as                                | subject                                                                                                                          | result                                                    |
| --- | ---------- | ------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------- |
| 1   | `c439eb65` | `441b7aad8bdd3632162fb3857c266c4dd2bc3958` | OME-194: record the UPDATE_SAFETY contract the update gate enforces                                                              | clean                                                     |
| 2   | `4caed08e` | `d97556587b8ea8cbe57158099a074ebcb77d1363` | OME-194: state reads, writes, locks, read-back refusal and operator needs in the webhook and agent key UPDATE_SAFETY mitigations | conflict in simulate 0104, resolved below                 |
| 3   | `49280485` | `b6bbc21c06067db18e50dada939ceaecd4e431bf` | OME-194: record that the update gate needs no UPDATE_SAFETY block on the four pure merge migrations                              | clean                                                     |
| 4   | `34012b61` | `8e8f77108b6d6c885a221359715acc48523a1afe` | OME-194: record the per-file mitigations, guard cites, gate and test proof, and the fields left for the owner                    | clean                                                     |
| 5   | `23b44be3` | `dfd9a851c3083672aad4fde4a2a9747b7075c76a` | Inventory Helm application writers and datastore dependencies                                                                    | clean                                                     |
| 6   | `0ecc1c8d` | `2c149725ec3f0a82a1838055dab48e2131394689` | Require a writer outage before the Helm credential migrations                                                                    | clean (CHANGELOG.md, INSTALLATION.md merged on their own) |
| 7   | `34f5a497` | `477858e5c3167266771a221399f4e26a4ee2b949` | Name the pre-upgrade writer stop in credential migration mitigations                                                             | clean                                                     |
| 8   | `f50dfcbf` | `cade84bfcc94fc2dd274a4732be31bfdee939a3e` | Record the Helm upgrade documentation and migration metadata checks                                                              | clean                                                     |

## R1. `futureagi/simulate/migrations/0104_remove_agent_definition_api_key.py` (commit 2)

Conflict: one hunk, the `mitigation` string of `UPDATE_SAFETY`. F7 carries F6's fix of 0104 (`027a966e`, `52016b2e`): the key check comes first, inside the executor alias scope, then the lock, the leftover-plaintext check, and a decrypt pass over every stored `encrypted_api_key` in primary-key chunks of 250 that refuses the whole migration on any failure. The fill's text described the earlier 0104 ("0104 does not decrypt", "Read-back refusal is 0103's").

Resolution:

- Code: F7's, byte for byte. Only the `UPDATE_SAFETY` assignment differs from F7. The AST outside `UPDATE_SAFETY` equals F7's.
- `mitigation`: the fill's structure (reads and writes, refusal with cite, read-back, lock and duration, reverse, legacy skip, operator), rewritten for F6's behaviour. The key check comes first, before the lock and before any row (`_agent_key_guard.py:19-31`). Every row is decrypted, and any failure refuses with nothing changed. A key that differs between the migrate job and the pods is not detected, so the operator checks it. The self cite points at `require_empty_api_key_column` as it stands in the resolved file. The fill's operator sentence was carried over in this commit; the signing commit replaces it (D2).
- `large_volume_rehearsal`: the fill's value. That hunk merged on its own; the signing commit sets it to `False`.
- The resolved text in this commit is 2652 characters, over the gate's 2000-character limit for `mitigation`. The signing commit shortens it to 1996 characters.

## R2. `CHANGELOG.md` (commit 6)

No conflict: git merged it on its own. Both sides' entries are kept: F7's `Self-hosted API port binds loopback (OME-609)` section and its Omega gateway entry, plus the fill's changed `Upgrade order` entry and new `Helm upgrades from 1.59 or earlier` upgrade note. Checked: the `+`/`-` lines of `git diff 158d0600 2c149725 -- CHANGELOG.md` equal those of `git diff 745fb5f2 0ecc1c8d -- CHANGELOG.md`.

## R3. `INSTALLATION.md` (commit 6)

No conflict: git merged it on its own. Both sides are kept: F7's OME-609 port-binding text (the API on `127.0.0.1` unless `BACKEND_BIND` widens it) and the fill's Helm upgrade paragraph that links `deploy/helm/futureagi/UPGRADING.md`. Checked the same way as R2.

## R4. Changes the signing commit makes beyond the S1 list

These keep the signed metadata true for F7 and within the gate's limits. Each is inside an `UPDATE_SAFETY` literal or a `migration-edit-reviews.json` row.

- `simulate 0103` mitigation: the fill said "0104 then refuses only on leftover plaintext and does not decrypt", which F6 made false. It now says that 0104 checks the key, refuses leftover plaintext and decrypts every stored ciphertext before its drop. It also states that an existing ciphertext must match any non-empty api_key.
- Every mitigation is at most 2000 characters (the gate's limit) after the PC-1 cite is added. To fit, the operator sentence is merged with the fill's "For self-host Helm, scale app workloads to 0" sentence, and a few phrases are shortened. In 0056, 0075, 0076, 0077 and 0103 the mitigation keeps the same number of source lines, so every line cite into these files still points at the same code.
- Changed mitigation lines carry none of the release wording list's banned words: each one found there was reworded with the same meaning (for example "through commit" for the lock span, and "does not" or "not" for the absolute forms).
- `migration-edit-reviews.json`: the file has one row per path ("name one migration path, once"). agentcc 0056 already has a row, so the FINAL `745fb5f2` sha is appended to that row's `before_sha256` (as it is to the 0076 and 0077 rows, whose earlier `after_sha256` was the FINAL sha), `after_sha256` is re-pinned, and the reason gains one OME-194 sentence. Three phrases in its existing reason that use banned release words are reworded with the same meaning ("is not sent", "no value", "does not run it again"). The row schema is closed (`path`, `before_sha256`, `after_sha256`, `reason`) and has no `reviewer` field, so no reviewer placeholder is written there.
