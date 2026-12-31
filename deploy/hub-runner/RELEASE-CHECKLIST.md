# Omega Hub release checklist

What has to be true before the Hub services go to staging, and then to a
production region. Every row names its source, or says **pending**. A pending
row is not done. Fill in a row when its evidence exists, and start the tables
again for a release that changes the commits below.

|                                                                          | Commit                                                                                                              |
| ------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------- |
| Future AGI, where the results below come from unless a row names another | `8f12d3ed942f`                                                                                                      |
| Omega, whose `hub/` holds the Official entries                           | `900bc262303c2361d4b0f0b55de804de913989bc` (`writtenFrom` in `futureagi/omega_hub/seeds/official-disclosures.json`) |

## Images

No release workflow builds these three. Build them from the release commit,
push them, record the digest here, and deploy by that digest.

| Image                   | Built from                                                         | Set in                                                            | Digest  |
| ----------------------- | ------------------------------------------------------------------ | ----------------------------------------------------------------- | ------- |
| `omega-hub-checker`     | `services/omega-hub-checker/Dockerfile`                            | Helm `hub.checker.image`; Compose `OMEGA_HUB_CHECKER_VERSION`     | pending |
| `omega-hub-runner`      | `services/omega-hub-checker/runner/build.sh`, from an Omega commit | Helm `hub.checker.runner.image`; Compose `OMEGA_HUB_RUNNER_IMAGE` | pending |
| `omega-hub-runner-host` | `deploy/hub-runner/Dockerfile`                                     | `OMEGA_HUB_RUNNER_HOST_VERSION` on the runner host                | pending |

- [ ] pending: the runner is built from the Omega commit above or a later one.
      `omega-hub-checker-ci.yml` tests with an older one (`OMEGA_COMMIT`).
- [ ] pending: the digest in `deploy/helm/futureagi/examples/hub.yaml` is an example;
      the values of the install name the recorded one.

## Tests

| What                                                                                                              | Commit         | Result                                                   |
| ----------------------------------------------------------------------------------------------------------------- | -------------- | -------------------------------------------------------- |
| The server's Hub tests: `futureagi/omega_hub/tests`, without the four files of the next row                       | `21ca9bbaa18c` | 832 passed, 2 skipped                                    |
| `test_seed.py`, `test_seed_disclosure_prose.py`, `test_disclosure_capacity.py`, `test_starting.py` in that folder | `21ca9bbaa18c` | 85 passed                                                |
| Disclosures against the Omega commit: `python3 futureagi/omega_hub/official_seed.py <exported omega dir>`         | `21ca9bbaa18c` | 27 of 27 match                                           |
| Import of all entries into an empty test database: `omega_hub_import_official --fill-missing`                     | `8f12d3ed942f` | 27 received                                              |
| Runner host files and the overlay's text: `deploy/tests/test_hub_runner_assets.py`                                | `853f56f912cd` | 6 passed                                                 |
| The production overlay as Compose renders it: `deploy/tests/test_production_compose_env_isolation.py`             | `853f56f912cd` | 8 passed                                                 |
| The checker's own tests, the sandbox required: `.github/workflows/omega-hub-checker-ci.yml`                       | `a1ba0d68808c` | passed (run 51925721507); pending for the release commit |
| The chart with the Hub on: `deploy/helm/futureagi/hack/check.sh`                                                  |                | pending                                                  |

## Official entries

**Approval** is a maintainer's review after the import into staging; no entry is
approved by being in this table. **Disclosure** compares the text's fingerprint
with the code. **Check** is one run of the checker's whole pipeline on a
development machine, with a runner image of the Omega commit above and `runc` as
the runtime. It does not replace the check under gVisor on staging. **Flags** are
what the reviewer has to look at; they do not stop an entry.

| Entry                    | Approval | Disclosure | Check                                             | Flags                                                                             |
| ------------------------ | -------- | ---------- | ------------------------------------------------- | --------------------------------------------------------------------------------- |
| `bank-voice-line`        | pending  | matches    | passed                                            | none                                                                              |
| `cafe-chat-page`         | pending  | matches    | passed                                            | `fetch-dynamic`, `raw-network`                                                    |
| `chatbot-with-memory`    | pending  | matches    | passed                                            | none                                                                              |
| `ci-release-gate`        | pending  | matches    | failed: `timeout` (note 1)                        | `child-process`, `env-enumeration`, `raw-network`, `writes-code`                  |
| `coding-agent`           | pending  | matches    | passed                                            | `child-process`, `writes-code`                                                    |
| `data-analyst`           | pending  | matches    | passed                                            | none                                                                              |
| `document-qa`            | pending  | matches    | passed                                            | none                                                                              |
| `engineering-team`       | pending  | matches    | passed                                            | `child-process`, `env-enumeration`, `keeps-running`, `writes-code`                |
| `first-agent`            | pending  | matches    | passed                                            | `child-process`, `env-enumeration`, `writes-code`                                 |
| `incident-team`          | pending  | matches    | passed                                            | none                                                                              |
| `local-web-gui`          | pending  | matches    | failed: `dynamic-import` (note 2)                 | `child-process`, `env-enumeration`, `raw-network`, `writes-code`                  |
| `mcp-notes-agent`        | pending  | matches    | passed                                            | `child-process`, `env-enumeration`, `writes-code`                                 |
| `notes-plugin`           | pending  | matches    | passed                                            | `child-process`, `writes-code`                                                    |
| `omega-coding-skills`    | pending  | matches    | passed                                            | none                                                                              |
| `payment-saga`           | pending  | matches    | failed: `judge`; passed with the change of note 3 | `child-process`, `env-enumeration`, `keeps-running`, `writes-code`                |
| `research-society`       | pending  | matches    | passed                                            | none                                                                              |
| `self-improving-agent`   | pending  | matches    | passed                                            | `writes-code`                                                                     |
| `serve-tools-over-mcp`   | pending  | matches    | passed                                            | none                                                                              |
| `shop-browser-assistant` | pending  | matches    | passed                                            | `raw-network`                                                                     |
| `slack-and-whatsapp`     | pending  | matches    | passed                                            | `child-process`, `env-enumeration`, `fetch-dynamic`, `raw-network`, `writes-code` |
| `society-tree`           | pending  | matches    | passed                                            | `child-process`, `env-enumeration`, `writes-code`                                 |
| `sql-analyst`            | pending  | matches    | passed                                            | none                                                                              |
| `summarize-feedback`     | pending  | matches    | passed                                            | none                                                                              |
| `support-org`            | pending  | matches    | passed                                            | `writes-code`                                                                     |
| `support-skill-pack`     | pending  | matches    | passed                                            | none                                                                              |
| `verified-task-tree`     | pending  | matches    | passed                                            | `child-process`, `env-enumeration`, `writes-code`                                 |
| `web-chat-app`           | pending  | matches    | passed                                            | `fetch-dynamic`, `raw-network`                                                    |

1. Its test starts the CLI many times. In four runs it was not finished after 240
   seconds; in the run that was measured it had used the one CPU that a run gets for
   all of them. A faster runner host may be enough. If not, the entry's test has to
   become shorter in Omega.
2. `hub/local-web-gui/main.test.mjs`, line 308, calls `import()` with a computed
   address, which the static scan refuses in every upload. The entry has to change
   in Omega, and its disclosure be confirmed again.
3. The entry leaves a private `.omega` folder in the home it shares with the judge,
   and the check result cannot be read. With `2d7d6a2fa745` the judge no longer looks into
   that folder, and the entry's check passes. The runner image has to hold that change.

## Staging

- [ ] pending: the checker has an address of the Hub API that it accepts. It refuses
      `http` to another host (`services/omega-hub-checker/src/client.mjs`). Compose:
      set `OMEGA_HUB_URL` to an HTTPS address without a path. Helm: the chart sets
      `http://<backend>:<port>` (`templates/hub/checker.yaml`), so the checker ends at
      its start. `hub.checker.extraEnv` can replace the address, but with
      `networkPolicy.enabled` the checker may reach only the backend's port 8000.
- [ ] pending: the checker starts against the runner host: its default runtime is
      `runsc`, and the preflight passes (`services/omega-hub-checker/bin/start.sh`).
- [ ] pending: `omega_hub_import_official --fill-missing` receives all 27 entries.
- [ ] pending: every entry's check ends in review under `runsc`.
- [ ] pending: an organization that has the Hub sees the approved entries in the
      list, and `future-agi/first-agent` opens.
- [ ] pending: an upload answers 201, and its check ends in review.
- [ ] pending: a maintainer approves one version and rejects another, and the
      submitter sees both.
- [ ] pending: stopping the checker during a check puts the job back in the queue.
- [ ] pending: a manifest with an unsafe `demo.redact` pattern ends with a finding
      while other checks go on.

## Production

- [ ] pending: every row above is done on staging.
- [ ] pending: the release owner gives the word for the first region.
- [ ] pending: the region's runner host is set up as in `README.md`: its own machine,
      its firewall, a client certificate that exists only on the checker's side.
- [ ] pending: the staging list is repeated in the region before the next region starts.
