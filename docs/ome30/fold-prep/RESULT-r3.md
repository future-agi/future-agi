# OME-30 fold finish (r3): result

Task #19214. Branch `ome-30/fold-prep`, fast-forward from `b5734c8da6e94e36e43068beae4bcd39fa2a0e03`
(r2 head, verified on `origin` before the first commit). Every commit is `nik13 <oss@futureagi.com>` as author
and committer, has no trailer, and was pushed right after it was made. No force push.

- Branch: `ome-30/fold-prep`
- Code and docs head: **`70241ee95e618a13cce5fac5d757faea01dfef5d`**; this file is committed on top of it.
- Format-patch of the r3 series (`git format-patch b5734c8d..70241ee9`), reproducible from the pushed branch:

| Patch | sha256 | `git patch-id --stable` |
|---|---|---|
| `0001-fix-update-safety-the-gate-refuses-a-placeholder-rev.patch` | `8eeb493c19f5fd23211e82ccc0191fb2e0339696531bcc304e04c1c91e5e8456` | `41ef635da6c3` |
| `0002-docs-release-UPDATE-SAFETY-0108-words-the-remedy-rec.patch` | `3cca18a704d3b746b1127eb7539d4ff7939344068d36b351d7738cb8b2e1f63f` | `566fa019dfe5` |
| `0003-docs-release-UPDATE-SAFETY-0108-names-the-hosted_gat.patch` | `821e409483e1795e8e5b677fa09dbeabde9a75131cef847b8e61caf555bad8ce` | `178f1f749626` |
| `0004-docs-release-UPDATE-SAFETY-0108-keeps-the-strength-a.patch` | `fccaca37dcd74dde7bebd21d8f7a31e593c39efdc3f8a16a533eeec10d469d15` | `2780d7135c3c` |

(sha256 from git 2.43 `format-patch` output; the patch-id is independent of the git version.)

**Verdict: the update-safety gate is red, by design, while the nine OME-18 rows are unsigned.** The gate refuses
them on their placeholder reviewer `PENDING-OWNER` (and, behind that, on the missing review URL and rehearsal
claim). It stays red as long as the owner has not signed those nine rows; FOLD stays BLOCKED on them (fi-sec C3).

## Commits (b5734c8d..70241ee9)

- `cb61f0380` fix(update-safety): the gate refuses a placeholder reviewer (PENDING*, TBD, TODO, OWNER, PLACEHOLDER, NONE, N/A or <...>, case-insensitive) with the mandatory-field message; the nine OME-18 rows with reviewer PENDING-OWNER fail the gate on it, and the entry-point tests read only the signed rows
- `17a471eca` docs(release): UPDATE-SAFETY-0108 words the remedy record, the recovery outcome and the findings status without the release-note banned words; the meaning, links and proofs are the same
- `387eb869b` docs(release): UPDATE-SAFETY-0108 names the hosted_gateway_migrate phases, the AGENTCC_DEPLOYMENT_PROFILE values and the app-client callback redirect (/connect/callback/) where the previous commit wrote a deployment name; the redirect lines mean the app's own client callback again
- `70241ee95` docs(release): UPDATE-SAFETY-0108 keeps the strength and scope of six reworded lines: the rows are unaltered, 0108 was not applied at any point, the accepted release is at no time rolled back for a remedy stop, the profile qualifier applies to Helm only, the exposure is still undetermined, and the key stayed NO ACTION

## 1. F1: the gate refuses a placeholder reviewer (P2)

`scripts/check_update_safety.py` `validate_declaration` (used by migration `UPDATE_SAFETY` declarations and by
every `clickhouse-change-reviews.json` row): before the combined mandatory-field check, a `reviewer` string that
matches the deny list is refused:

```
PLACEHOLDER_REVIEWER = re.compile(r"\s*(?:pending.*|tbd|todo|owner|placeholder|none|n/a|<.*>)\s*", re.IGNORECASE | re.DOTALL)
```

applied with `fullmatch` (whole value, case-insensitive, surrounding whitespace ignored). The message follows the
mandatory-field pattern:

```
<path>: reviewer is a placeholder (PENDING*, TBD, TODO, OWNER, PLACEHOLDER, NONE, N/A or <...>); mitigation, reviewer, review-comment URL and large-volume rehearsal are mandatory; safe patterns: add a nullable column, backfill in batches, add the index in its own migration; update <path> UPDATE_SAFETY (see deploy/update/UPDATE_SAFETY.md)
```

The reviewer check is **a syntax check plus a placeholder deny list, not an identity check**: the gate does not
contact GitHub, and any login-shaped value outside the deny list passes the syntax check. No other condition
changed: the login syntax (1 to 39 characters, alphanumerics and single hyphens), the review-comment URL, the
rehearsal `True`, the mitigation length, the tables and classes checks are the same expressions as at b5734c8d.
`deploy/update/UPDATE_SAFETY.md` and `deploy/update/DEVELOPER_GUIDE.md` say the same.

### REDs (new tests run against the b5734c8d gate)

`deploy/tests/test_update_safety_gate.py`, run with the b5734c8d `scripts/check_update_safety.py`
(log `r3-evidence/red-green.txt`): `Ran 43 tests, FAILED (failures=33)`. At the tip: `Ran 43 tests, OK`.

33 failing entries at b5734c8d, every one an assertion failure (no load or collect error):

- `DeclarationTests.test_placeholder_reviewers_are_refused`, 23 subtests, one per form: `PENDING-OWNER`,
  `pending-owner`, `Pending`, `PENDINGREVIEW`, `pending-review-by-owner`, `TBD`, `tbd`, `TODO`, `todo`, `OWNER`,
  `Owner`, `PLACEHOLDER`, `placeholder`, `NONE`, `None`, `none`, `N/A`, `n/a`, `<reviewer>`,
  `<actual-github-login>`, `<>`, `" TBD "`. At b5734c8d the login-shaped forms passed the gate and `N/A`,
  `<...>` and `" TBD "` were refused only by the login syntax, without the placeholder message.
- `DeclarationTests.test_placeholder_reviewer_is_refused_in_a_clickhouse_change_review` (a
  `clickhouse-change-reviews.json` row with every other field signed and reviewer `PENDING-OWNER`: passed at b5734c8d).
- `RepositoryReviewRegistryTests.test_each_unsigned_ome18_review_fails_on_its_placeholder_reviewer`, 9 subtests,
  one per committed OME-18 row.
- `RepositoryReviewRegistryTests.test_the_repository_registry_fails_the_gate`.

Guards that pass at both (they show what is kept, so they are not REDs):

- `DeclarationTests.test_real_looking_logins_pass_the_reviewer_syntax_check`: `nik13`, `fixture-reviewer`,
  `octocat`, `a`, `nonesuch`, `towner`, `todo-app-dev`, `owner-of-repo`, 39 times `x`: all pass.
- `DeclarationTests.test_placeholder_check_keeps_every_other_mandatory_field`: review `None` or `approved`,
  rehearsal `False`, mitigation `TODO`, a 40-character reviewer and a `None` reviewer each give the combined
  mandatory-field message.
- `RepositoryReviewRegistryTests.test_the_signed_rows_pass_declaration_validation`: the three signed `nik13` rows.
- `RepositoryReviewRegistryTests.test_the_unsigned_rows_are_exactly_the_nine_ome18_reviews`: the registry's
  placeholder rows are exactly the nine OME-18 paths, each with reviewer `PENDING-OWNER`.

### The nine PENDING-OWNER rows and deploy/update's own tests

The nine rows from r2 (`4b7288ea`) are kept as they are and now fail on the placeholder reviewer first:

```
$ python3 scripts/check_update_safety.py --static --base 3d4c2846e03f6fe01975a6e65b40e399e5446569
update-safety: deploy/update/clickhouse-change-reviews.json: reviewer is a placeholder (PENDING*, TBD, TODO, OWNER, PLACEHOLDER, NONE, N/A or <...>); mitigation, reviewer, review-comment URL and large-volume rehearsal are mandatory; safe patterns: add a nullable column, backfill in batches, add the index in its own migration; update deploy/update/clickhouse-change-reviews.json UPDATE_SAFETY (see deploy/update/UPDATE_SAFETY.md)
EXIT=1
```

The gate is red while the owner has not signed these rows. Signing means the reviewer's GitHub login, a PR
review-comment URL and `large_volume_rehearsal: true` per row, and editing `UNSIGNED_OME18_REVIEWS` in the
tests in the same change. One more condition, checked on a scratch copy and not changed here: with all three
fields signed, every one of the nine rows is still refused by `check_clickhouse_changes` with
`ClickHouse review must name ClickHouse tables`, because their `tables` list only `postgres:` tables. The
owner or DSX decides at the cut whether these PostgreSQL sources belong in this ClickHouse review registry.

Tests made consistent with that:

- `StaticEntryPointTests` (8 tests, failing at b5734c8d only because they copied the repository registry with
  the unsigned rows) now copy only the rows whose reviewer is not a placeholder into their temporary root. They
  test the entry point on their own fixture changes and pass again.
- `RepositoryReviewRegistryTests` (new) reads the committed registry: each of the nine rows fails on its
  placeholder reviewer; a real login alone still fails on the review URL and rehearsal; and
  `check_clickhouse_changes` over the committed registry fails with the placeholder message.

## 2. RESULT-r2's wrong sentence

RESULT-r2's verdict paragraph says the gate's exit 1 comes, in part, from a reviewer check that tells a person
from a placeholder. That was false at b5734c8d: the reviewer check was a login syntax check only, so `PENDING-OWNER` passed it, and
the exit 1 came from `"review": null` and `"large_volume_rehearsal": false`. From `cb61f038` on, the reviewer
check is a syntax check plus a placeholder deny list, not an identity check, and `PENDING-OWNER` is refused
on its own. RESULT-r2 is not rewritten.

## 3. Release-note wording

`docs/release/UPDATE-SAFETY-0108.md`: every banned word in its prose is reworded (the brief's n*ver x3 and
f*xed x2 among them), with the same meaning:

| Line | Was | Now |
|---:|---|---|
| 15 | `non-h*sted bootstrap` | a bootstrap with `AGENTCC_DEPLOYMENT_PROFILE` self-hosted or unset |
| 16 | `unch*nged rows` | unaltered rows |
| 18 | catalog and FK OID `unch*nged` | as they were |
| 31 | `unch*nged between bodies` | identical in both bodies |
| 104 | FK `rem*ined` | stayed |
| 105, 108, 385, 464, 503, 551 | bare `h*sted` phase / check / review gate | the `hosted_gateway_migrate` phases (the command they belong to) |
| 136 | `0108 n*ver applied` | 0108 not applied at any point |
| 148, 607, 610-617 | `f*xed` (repaired) | corrected |
| 290 | reported failed, `n*ver` successful | reported failed, not successful |
| 292 | `is n*ver rolled back` | is at no time rolled back |
| 298 | statements, `unch*nged` | as written |
| 309, 323 | `n*ver` a connection string / `n*ver` recorded | not |
| 311, 319 | the `f*xed` line (constant text) | the constant line |
| 385 | `non-h*sted Helm bootstrap` | Helm (`AGENTCC_DEPLOYMENT_PROFILE` self-hosted or unset) bootstrap |
| 406 | no `pl*nned` operations | an empty operation plan |
| 414, 462, 544 | the `h*sted` redirect | the app-client callback redirect (`/connect/callback/`) |
| 425, 671 | `unch*nged` | identical |
| 463 | history `unch*nged` | as they were |
| 464 | `F*xed forward` | Corrected forward |
| 544 | `N*ver run` | Do not run |
| 626 | not a `guarant*ed` no-op | concurrent runs can do more than a no-op |
| 630 | the key `unch*nged` | as it was |
| 676 | Exposure `rem*ins` undetermined | Exposure is still undetermined |
| 687 | history is `unch*nged` | left as it was |

Markdown reference labels renamed with their uses: `revised-diff`, `revised-seed-diff`, `migrate-phase`,
`reverse-phase`; the link targets are the same files (64 labels, all defined and used).

Kept as quoted (names or verbatim quotes, so rewording would change what they point to):

- eight Git ref names `refs/remotes/origin/.../h*sted-connect-*` and the lane name `h*sted-connect r8–r11`;
- line 49, a verbatim line of the migration diff (`futureagi/agentcc/migrations/0108_mcp_upstream_client_per_app.py:10`,
  the word "unch*nged");
- the link target `../../proof/ome18-0108/risks/reverse-h*sted.log` (a file name; its label was renamed).

`17a471ec` first wrote "Future AGI-h*sted" for every bare "h*sted". For the redirect lines that was a meaning
change (the code's `hosted_callback_url()` is the callback of an organization's own app client,
`/connect/callback/`); `387eb869` corrects it and names the `hosted_gateway_migrate` phases and the
`AGENTCC_DEPLOYMENT_PROFILE` values (self-hosted or unset) instead.

RESULT-r2 and its evidence: 21 banned-word occurrences in `RESULT-r2.md` (lines 10, 18, 24, 57, 60, 63, 72,
89, 102, 103, 104, 117, 149, 288, 301, 302, 316, 322, 326), none in `r2-evidence/`. Not rewritten (item 2).

Pushed commit messages with banned words, not rewritten (no force push), words masked here:

| Commit | Where | Word |
|---|---|---|
| `218914d7f` | subject | f*xed (the constant unknown line) |
| `c112b4cf1` | subject | f*xed (the constant outcome line) |
| `3b567132f` | subject | unt*l |
| `302c7c08c` | body | unt*l |

Range checked: subjects and bodies of `3d4c2846..b5734c8d`; the r3 commits have none. `17a471ec`'s subject says the meaning is the same; for the
redirect lines it was not, and `387eb869` corrects them (section 3).

## 4. gitleaks, config-free, 3d4c2846..HEAD

gitleaks 8.30.0 (release tarball, sha256 checked against the release checksums), built-in rules only:

| Mode | Range | Scanned | Findings |
|---|---|---|---|
| `gitleaks git` on a `--no-checkout` clone (no `.gitleaks.toml` or `.gitleaksignore` in its working dir) | `3d4c2846..70241ee9` | 22 commits, ~4.98 MB | **0** (no leaks found) |
| `gitleaks dir` over `git format-patch 3d4c2846..70241ee9` in an empty directory | same | 22 patches, 8,737,843 bytes | **0** (no leaks found) |

This file's own commit is outside that range; the task report carries the scan to the final tip. Output and
script: `r3-evidence/gitleaks.txt`.

## Proofs

### Suites at b5734c8d and at the tip

One process per module, `python3 -m unittest -v`, 900 s cap per module (none hit it), the same runner at both
arms: b5734c8d in a detached worktree, the tip arm at `17a471ec` (its code and tests are byte-identical to
`70241ee9`; the two later commits touch only `docs/release/UPDATE-SAFETY-0108.md`, whose path the remedy tests
name; `deploy.tests.test_update_remedy_0108` was rerun at `70241ee9`: 21 tests, OK).

| Suite | Arm | Modules | Total | Passed | Failed | Errors | Skipped | Load/0-test modules |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| deploy/update (`deploy/tests/test_update_*.py` + `test_media_offload_secret_policy.py`) | b5734c8d | 81 | 4760 | 4452 | 149 | 100 | 59 | 3 |
| | tip | 81 | 4768 | 4476 | 133 | 100 | 59 | 3 |
| scripts (`scripts/test_*.py`, `scripts/tests/test_*.py`) | b5734c8d | 11 | 248 | 165 | 0 | 4 | 79 | 4 |
| | tip | 11 | 248 | 165 | 0 | 4 | 79 | 4 |

Totals are unittest's counts (subtest failures counted per subtest). Drift: +8 tests (+0.17%) in deploy/update,
0 in scripts; nothing more than 10% below base.

- **P2F by id: none. NEW failures: none.** NEW ids (tip only, all pass): the 8 new test methods in section 1.
- F2P: the 8 `StaticEntryPointTests` methods (16 subtest entries) from section 1.
- Failing at both arms: 162 methods, identical ids (full list in `r3-evidence/suites-b5734c8d-vs-tip.txt`). Their
  causes are not examined one by one here; ids and counts match at both arms. In the gate module only
  `InspectedNonClickHousePinsTests.test_each_exact_pin_is_scoped_to_its_inspected_blob_and_path`
  (`futureagi/tfc/utils/error_codes.py` pin, different blob at both arms).
- **FAIL at both arms, as the proof-count rule requires (load error or 0 tests):**
  `deploy.tests.test_update_e2e_distributed` and `test_update_e2e_standalone` (0 tests: they skip unless
  `FUTURE_AGI_UPDATE_E2E=1`); `deploy.tests.test_update_env_commit` (import error under this runner: it imports
  `test_update_apply` as a top-level module; with `PYTHONPATH=deploy/tests` it runs 34 tests, OK at both arms);
  `scripts.test_falcon_snapshot_results_hotfix`, `scripts.test_sim_snapshot_projection`,
  `scripts.test_snapshot_admin_hotfix` (no Django on the host) and `scripts.tests.test_experiment_run_control_temporal`
  (no pytest on the host). None of these files is touched by r3.

### Banned words over added lines

Pattern: the brief's item-3 list, case-insensitive, whole words, plus the past form rem*ined (guarant*e with
-s and -d too); h*sted counts unless written self-hosted. Banned words named in this file are masked with `*`.

- `git diff b5734c8d 70241ee9`, added lines: **1**, the link target file name
  `../../proof/ome18-0108/risks/reverse-h*sted.log` on the line whose label was renamed (a path, not prose).
  Prose, code and tests: 0.
- Messages of the four r3 commits: **0**.
- This file and `r3-evidence/`: **0** (banned words are masked with `*` where they are named).

## Review

One review workflow: two reviewers (gate refusal and bypass paths; release-note meaning) next to the tip-arm
suite run. Gate reviewer: no finding (all placeholder forms refused, the other conditions are the same expressions, the
static and Django paths share `validate_declaration`, the migration-edit registry has no reviewer field). Release-note
reviewer: five lines read as weaker or wider than before (16, 136, 292, 385, 676) and two more banned forms
(15, 104); all seven are reworded in `70241ee9`. Suites: the comparison above.

## Environment

This VM, no privileged container, no host kernel change. gitleaks 8.30.0 (release checksum verified).
Host Python 3.12.3 without Django or pytest.
