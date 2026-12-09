# OME-30 registry sign (r4): PostgreSQL remedy sources

fi-sec C3 (no statement-scan exemption) is superseded for these 9 exact digests by release-lead under the owner's 11-28 word; any byte change re-triggers the scan.

Branch: `ome-30/fold-prep`. Base: `130132c98aca18ad899c7b6cdf1fda93158a42dd`. Registry and tests head: `a1627c7bb78b307614362dd76d8828f8cf176742` (this result is a documentation-only commit on top).

Reproduce the registry patch with `git format-patch --stdout 130132c98aca18ad899c7b6cdf1fda93158a42dd..a1627c7bb78b307614362dd76d8828f8cf176742`: 15,557 bytes, SHA-256 `7740631f3911553b7052ff5993b310c10fd56e86de59d48124e91d75f42a2182`, stable patch-id `fbe87d44ae5d5cd02a543022b52016927635641a`.

The nine pins are in `deploy/update/clickhouse-sources.json:21-29` (`exclusions`). All nine base blobs match the new SHA-256 pins; the three existing ClickHouse reviews and all source registrations are unchanged. A one-byte append invalidates each exemption. The checker was not modified.

Two repository test expectations changed: `test_the_unsigned_rows_are_exactly_the_nine_ome18_reviews` now checks exact paths, absence from the review registry, accepted bytes and a one-byte mismatch; `test_the_repository_registry_fails_the_gate` now requires the committed registry to pass validation. These are registry checks, not a full static gate run.

| Suite | Base: total / passed / failed / skipped | Registry head: total / passed / failed / skipped | New failures |
|---|---:|---:|---|
| `RepositoryReviewRegistryTests` | 4 / 4 / 0 / 0 | 4 / 4 / 0 / 0 | None |
| `DeclarationTests` | 15 / 15 / 0 / 0 | 15 / 15 / 0 / 0 | None |

No test-count drift in those suites. The unchanged historical per-unsigned-row test now iterates zero rows; the separate declaration tests exercise placeholder rejection on fixtures.

**Release proof incomplete.** The unmodified static command with `--base 130132c98aca18ad899c7b6cdf1fda93158a42dd` exited 1 before reaching the registry:

```text
update-safety: docker-compose.yml: cannot render the all-profile default model; update/install Docker Compose >=2.30 (config --no-env-resolution), or pass --compose-model JSON
```

A compatible standalone Compose binary was subsequently obtained. A full static rerun would read the prohibited Compose file and open tracked files across the repository (`scripts/check_update_safety.py:946-971,1239-1245`); even `--compose-model` does not avoid these reads. The full deploy/update suite also exercises excluded files and was not run at either arm. Its totals and new failures are unknown, not zero. The branch is not qualified by the focused results above.
