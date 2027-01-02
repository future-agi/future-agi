# Guardrail credential blob check

Use this check to find guardrail checks that look configured but have lost
their saved credentials. It only reads. It never prints a credential.

## Background

When a guardrail check is saved with a credential (`api_key`, `secret_key`,
`access_key`, `password`, `token`, `client_id` or `client_secret`), the value
moves into the policy's encrypted blob,
`agentcc_guardrail_policy.encrypted_check_configs`. The stored check keeps the
placeholder `"__encrypted__"` in its place. Org configs that use the check keep
the same placeholder and point at the policy with `_policy`.

When the config is pushed to the gateway, the placeholder is replaced with the
value from the blob. If the blob is empty, the placeholder is dropped, so the
gateway gets the check with no credential. The UI still shows the
placeholder, so the check looks configured. Saving it again with the
placeholder writes nothing back; someone has to type the credential again.

Upgrades must never change these blobs. `reconcile_oss_upgrade_data` (run
after every `migrate` and by `bootstrap_install`) has no guardrail step, and
its summary reports a `guardrail_secret_blobs` count read before and after
the run. A drop logs the warning
`guardrail_secret_blobs_dropped_during_reconcile`. A drop during a rolling
deploy can also come from users editing their checks at that moment, so
treat the warning as a reason to run this check, not as proof of loss.

## When to run it

- After an upgrade, if guardrail checks stop blocking or a partner guardrail
  reports authentication errors.
- When the reconcile summary or logs show the warning above.
- Before and after restoring a database backup, to compare.

## How to run it

Connect with a read-only session so nothing can be written by mistake:

```sh
PGOPTIONS='-c default_transaction_read_only=on' psql "$DATABASE_URL"
```

The queries select ids, counts and timestamps only. They never select the
`checks` content or the blob.

### Query 1: policies with placeholders and an empty blob

```sql
SELECT p.organization_id,
       p.id AS policy_id,
       p.name AS policy_name,
       p.updated_at,
       (
           SELECT count(*)
           FROM jsonb_array_elements(
               CASE WHEN jsonb_typeof(p.checks) = 'array'
                    THEN p.checks ELSE '[]'::jsonb END
           ) AS c
           WHERE strpos(c::text, '"__encrypted__"') > 0
       ) AS checks_with_placeholder
FROM agentcc_guardrail_policy p
WHERE p.deleted = false
  AND (p.encrypted_check_configs IS NULL
       OR octet_length(p.encrypted_check_configs) = 0)
  AND strpos(p.checks::text, '"__encrypted__"') > 0
ORDER BY p.organization_id, p.name;
```

The console policy is named `__ui_guardrails__`. Credentials typed on the
gateway guardrails page land there.

### Query 2: org configs that point at a policy with no blob

```sql
SELECT oc.organization_id,
       oc.id AS org_config_id,
       oc.version AS org_config_version,
       ref.policy_ref,
       (p.id IS NULL) AS policy_missing
FROM agentcc_org_config oc
CROSS JOIN LATERAL (
    SELECT DISTINCT chk ->> '_policy' AS policy_ref
    FROM jsonb_path_query(
        oc.guardrails,
        'lax $.** ? (@.type() == "object" && exists (@."_policy"))'
    ) AS chk
    WHERE strpos(chk::text, '"__encrypted__"') > 0
) AS ref
LEFT JOIN agentcc_guardrail_policy p
       ON p.id::text = ref.policy_ref
      AND p.organization_id = oc.organization_id
      AND p.deleted = false
WHERE oc.deleted = false
  AND oc.is_active = true
  AND (p.id IS NULL
       OR p.encrypted_check_configs IS NULL
       OR octet_length(p.encrypted_check_configs) = 0)
ORDER BY oc.organization_id;
```

`policy_missing = true` means the check points at a policy that was deleted
or belongs to another org. The push treats that the same way as an empty
blob.

### Django shell version

Use this when you have shell access to a backend pod but not to `psql`. It
runs the same rule as Query 1 through the ORM and prints only ids and
timestamps. The two settings open the shell for this one process on a
self-hosted install; Future AGI Cloud always refuses it, so use Query 1 there.

```sh
NO_STARTUP_DB_MUTATIONS=false ALLOW_OPERATOR_SHELL=true python manage.py shell -c '
import json
from agentcc.models import AgentccGuardrailPolicy as P
qs = P._base_manager.filter(deleted=False).only(
    "id", "organization_id", "name", "updated_at", "checks", "encrypted_check_configs"
)
hits = [
    (str(p.organization_id), str(p.id), p.name, p.updated_at.isoformat())
    for p in qs.iterator()
    if not p.encrypted_check_configs and "\"__encrypted__\"" in json.dumps(p.checks)
]
print(len(hits))
for row in hits:
    print(*row)
'
```

## Reading the results

- No rows: no check is missing its credential.
- Rows: each listed org has checks that reach the gateway without a
  credential. Restore `encrypted_check_configs` for the listed policy ids
  from a backup taken before the loss (compare `updated_at`), or ask the org
  to enter the credentials again on the guardrails page.
- The blob is encrypted with `INTEGRATION_ENCRYPTION_KEY`. A restored blob
  only works if the deployment still uses the key it was encrypted with.

These rows do not say why a blob is empty. Prism migration `0026`
(`clear_stuck_ui_guardrails_encrypted_configs`) cleared `__ui_guardrails__`
blobs once on purpose, on upgrades past that migration, and asked users to
save their credentials again. Rows left over from that look the same as rows
lost later. Use `updated_at` and your backups to tell them apart.
