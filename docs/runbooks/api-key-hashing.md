# API Key Secret Sealing and Hashing Runbook

`OrgApiKey` secrets use one unified at-rest scheme shared by Django and `fi-collector`:

- **Schema:** `accounts/0044_orgapikey_seal_secret_key` adds nullable `secret_key_hash` and `secret_key_hint` columns alongside `secret_key`.
- **Verifier format:** `hmac-sha256$<pepper_id>$<hex>` computed from the plaintext secret under `FI_API_SECRET_PEPPER` (at least 32 characters).
- **Encrypted secret storage:** `secret_key` is sealed as an `enc::` Fernet token under persistent `INTEGRATION_ENCRYPTION_KEY` once both `INTEGRATION_ENCRYPTION_KEY` and `FI_API_SECRET_PEPPER` are configured.
- **Readers:** Django (`X-Api-Key`, Langfuse Basic, MCP) and `fi-collector` (`pgresolver`) look keys up by unique `api_key` and verify `secret_key_hash` in constant time against `FI_API_SECRET_PEPPER` and any `FI_API_SECRET_PEPPERS_RETIRED` entries, while continuing to accept legacy plaintext rows until post-rollout sealing runs.

## Environment Variables

- `FI_API_SECRET_PEPPER`: server-side HMAC-SHA256 pepper (minimum 32 characters). Must match across Django backend, workers, bootstrap/reconcile jobs, and `fi-collector`.
- `FI_API_SECRET_PEPPERS_RETIRED`: optional comma-separated list of previous peppers still accepted for verification during rotation.
- `INTEGRATION_ENCRYPTION_KEY`: persistent Fernet key required to seal `secret_key` at rest (`enc::`).

Keep an offline escrow copy of both `FI_API_SECRET_PEPPER` and `INTEGRATION_ENCRYPTION_KEY` in your secret manager.

## Running the Commands

Except for `seal_org_api_keys --status`, the commands below write, and an ordinary backend process refuses them. Run them as a one-off process with `SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator NO_STARTUP_DB_MUTATIONS=false` in its environment. In a container of its own, make `python` the entrypoint: the image's start script ignores the command and runs the migrations. `deploy/update/README.md` (Compose) and `deploy/helm/futureagi/UPGRADING.md` (Helm) have the full commands.

## Rolling Upgrade Order

1. Deploy this release's `backend`, workers, and `fi-collector` with `FI_API_SECRET_PEPPER` and `INTEGRATION_ENCRYPTION_KEY` configured. During rollout, new pods authenticate both legacy plaintext rows and `hmac-sha256$` hashes while older pods still read plaintext rows without a 401 window.
2. After all pods and collectors run this release, execute the post-rollout sealing step (run automatically by the Helm post-upgrade Job and Distributed `post-rollout-reconcile`, or manually on production Compose):

```bash
python manage.py reconcile_oss_upgrade_data --phase post-rollout
```

3. Verify convergence with the read-only status gate (safe inside `NO_STARTUP_DB_MUTATIONS=true` pods):

```bash
python manage.py seal_org_api_keys --status --check
```

`--status --check` prints JSON counts (`total`, `sealed`, `legacy_plaintext`, `missing_hash`, `rehash_needed`, `missing_hint`, `undecryptable`) and exits non-zero if `FI_API_SECRET_PEPPER` is configured and any row still needs sealing, hashing, rehashing, or recovery.

## Rotating `FI_API_SECRET_PEPPER`

1. Move the current `FI_API_SECRET_PEPPER` value into `FI_API_SECRET_PEPPERS_RETIRED` and set a new 32+ character value for `FI_API_SECRET_PEPPER` on Django (backend, workers, bootstrap) and `fi-collector`.
2. Roll all pods and `fi-collector` so every reader accepts both peppers.
3. Rehash existing rows under the new active pepper:

```bash
python manage.py seal_org_api_keys
python manage.py seal_org_api_keys --status --check
```

4. Once `--status --check` passes (`rehash_needed: 0`), remove the old pepper from `FI_API_SECRET_PEPPERS_RETIRED` and roll again.

## Rollback to a Pre-0044 Release

Earlier releases compare `secret_key = <plaintext>` directly and cannot authenticate `enc::` sealed rows. Before rolling back to an image that predates `accounts/0044_orgapikey_seal_secret_key`:

1. Stop this release's writers (`backend`, workers, `fi-collector`).
2. Restore plaintext `secret_key` values while `INTEGRATION_ENCRYPTION_KEY` is still available. This also clears `secret_key_hash`, so the keys still work if the next upgrade starts with another `FI_API_SECRET_PEPPER`:

```bash
python manage.py seal_org_api_keys --reverse
```

3. Confirm `legacy_plaintext == total` and `undecryptable == 0` via `python manage.py seal_org_api_keys --status`, then roll back.
