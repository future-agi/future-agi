# API key secret hashing

Organization API keys (`accounts_orgapikey`) store their secret in plaintext
(`secret_key`). This release adds the first, expand-only step towards storing
a hash only: every key can also store `secret_hash`, an HMAC-SHA256 of its
secret under a pepper. Nothing is cleared or dropped, so upgrading to this
release and rolling back from it need no backup.

## What this release does

- Migration `accounts/0041_orgapikey_secret_hash` adds the nullable
  `secret_hash` column. It is schema only and reads no row.
- With `FI_API_SECRET_PEPPER` set, every save of a key writes the hash of its
  secret beside the plaintext.
- Django (`X-Api-Key` with `X-Secret-Key`, Langfuse Basic auth, MCP) and
  fi-collector authenticate a key by its stored plaintext while it has one,
  and by its hash only when the plaintext is empty. A wrong secret reads as
  an unknown key, before expiry or key type is checked.
- `manage.py api_secrets backfill` hashes every key that has no hash of its
  current secret under the current pepper. It covers every key type and
  soft-deleted keys, and it scans again until a pass writes nothing, so keys
  that old pods insert while it runs are hashed too.
- `manage.py api_secrets status` prints, per key type: total, hashed,
  unhashed, stale (a hash of another secret or another pepper), hash_only and
  unusable (neither a secret nor a hash). It exits non-zero while any key is
  unhashed or stale.
- Every bootstrap runs `backfill` then `status` right after `migrate`: the
  Helm bootstrap Job, the Distributed `postgres-schema-bootstrap`, the
  Standalone bootstrap (also on boots that skip migrate) and `entrypoint.sh`.
  The pair is tried three times; then the bootstrap fails and the rollout
  stops. Without a pepper both steps print `pepper not configured` and pass.
  The production compose overlay (`deploy/docker-compose.production.yml`)
  only checks migrations; run `manage.py api_secrets backfill` and
  `manage.py api_secrets status` in the operator job that applies them.

A missing pepper never stops the app from starting, and the pepper is never
logged or printed.

## Turning it on

1. Generate a pepper: a long random string, for example
   `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.
2. Store it where your other application keys live:
   - Helm: `secrets.extra.FI_API_SECRET_PEPPER`, or a key named
     `FI_API_SECRET_PEPPER` in `secrets.existingSecret`. The chart passes it
     to the backend, the workers, the bootstrap Job and fi-collector.
   - Standalone: `FI_API_SECRET_PEPPER=...` in `.env`.
   - Distributed: `FI_API_SECRET_PEPPER=...` in `.env`; the compose file
     passes it to every backend service and to fi-collector.
3. Escrow it with your database backups. A later release that clears the
   plaintext makes the pepper the only way to check a key; a backup restored
   without its pepper then has no working key.
4. Upgrade or restart. The bootstrap hashes every key. Check with
   `manage.py api_secrets status` (allowed in a running backend pod, as it
   writes nothing).

## Changing the pepper

Plaintext secrets are still stored, so a new pepper needs no grace period:
set the new value everywhere and run the bootstrap (or
`manage.py api_secrets backfill`). Every hash is rewritten under the new
pepper, and `status` reports the rest as stale until it is.

## Before any release clears the plaintext

The destructive step (the snapshot migration `0027_seal_api_secrets`, which
empties `secret_key`) is deferred. It may ship only in a later release, and
only when all of these hold on the target install:

- Hash-aware readers (this release or later) run on every Django pod and every
  fi-collector. Older readers match on the plaintext and refuse every key
  whose plaintext is empty, which is a 401 for every SDK and API call.
- `manage.py api_secrets status` reports 0 unhashed and 0 stale keys.
- A restorable backup exists together with its pepper.
- The remaining users of the plaintext are moved off it: the key revocation
  channel (`accounts.key_cache`), the platform's own span emitter
  (`tracer.services.collector_ingest`), the gateway config push
  (`agentcc.services.config_push`), the hosted harness gateway
  (`simulate.services.hosted_harness_gateway`) and the keys API that shows a
  key's secret (`accounts.views.keys`).
- Keys whose secret must stay recoverable (system and ingest keys) keep an
  encrypted copy.

Until then, rolling back to an older release is safe: it reads the plaintext,
which this release keeps.
