"""Read every seeded secret back at a TO-tree database state.

Run with the TO tree (or a scratch copy of it) as the working directory:
    python <this file> [--writes <json with old-writer (id, name, seq)>]
Decrypts through TO's real codecs (agentcc.services.webhook_credential_storage,
simulate.services.agent_api_key_storage, agentcc.services.org_config_secrets)
and compares each value with its synthetic seed INSIDE this process. Prints one
``QUAL-READBACK`` JSON line of counts and row ids; never a key, ciphertext or
value.
"""

import argparse
import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django  # noqa: E402

django.setup()

from django.db import connection  # noqa: E402

import synthetic  # noqa: E402


def _columns(table):
    with connection.cursor() as cursor:
        return {c.name for c in connection.introspection.get_table_description(cursor, table)}


def _rows(table, columns, ids):
    if not ids:
        return {}
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT id, {', '.join(columns)} FROM {table} WHERE id = ANY(%s::uuid[])",
            [list(ids)],
        )
        return {str(r[0]): dict(zip(columns, r[1:])) for r in cursor.fetchall()}


def _json(value):
    return json.loads(value) if isinstance(value, str) else value


def _strict(value):
    return json.dumps(value, sort_keys=True, allow_nan=False)


def _expected_headers(original):
    """The delivered headers a seed must read back as, defined here and NOT by
    the migration's own helper: a dict as is, a list of [name, value] pairs as
    a dict; anything else is a malformed original (needs re-entry)."""
    if isinstance(original, dict):
        return original, False
    if isinstance(original, list) and all(isinstance(p, list) and len(p) == 2 and isinstance(p[0], str) and p[0] for p in original):
        return {name: value for name, value in original}, False
    return original, True


def webhooks(extra):
    seeded = {r["id"]: r for r in synthetic.webhooks()}
    for item in extra.get("webhooks", []):
        seeded[item["id"]] = dict(
            id=item["id"], secret=synthetic.old_writer_secret("a", item["name"], item["seq"]),
            headers=synthetic.old_writer_headers(item["name"], item["seq"]), old_writer=True,
        )
    cols = _columns("agentcc_webhook")
    plain_cols = sorted({"headers", "secret"} & cols)
    plain = {"headers", "secret"} <= cols
    enc = {"encrypted_headers", "encrypted_secret", "credential_storage_version"} <= cols
    wanted = ["organization_id", "url"] + (["headers", "secret"] if plain else []) + (
        ["encrypted_headers", "encrypted_secret", "credential_storage_version"] if enc else [])
    rows = _rows("agentcc_webhook", wanted, seeded)
    if enc:
        from agentcc.services import webhook_credential_storage as codec
    out = Counter()
    missing, mismatched, plain_mismatched, stale = [], [], [], []
    for rid, spec in seeded.items():
        row = rows.get(rid)
        if row is None:
            missing.append(rid)
            continue
        out["rows"] += 1
        if plain:
            ok = row["secret"] == spec["secret"] and _strict(_json(row["headers"])) == _strict(spec["headers"])
            out["plaintext_matched"] += int(ok)
            if not ok:
                plain_mismatched.append(rid)
        if not enc or row["credential_storage_version"] is None:
            out["not_encrypted"] += 1
            if not (plain and rid not in plain_mismatched):
                mismatched.append(rid)
            continue
        fields_ok = True
        for field in ("secret", "headers"):
            ctx = codec.StorageContext(str(row["organization_id"]), rid, field, row["url"])
            blob = row["encrypted_" + field]
            blob = bytes(blob) if blob is not None else None
            want, malformed = (_expected_headers(spec[field]) if field == "headers"
                               else (spec[field], not isinstance(spec[field], str)))
            try:
                got = codec.decrypt_for_delivery(
                    ctx, storage_version=row["credential_storage_version"], ciphertext=blob)
                if malformed:  # a malformed original must not be deliverable
                    fields_ok = False
                # Type-strict equality. Key order is not compared: v1.59.1 kept
                # headers in jsonb, which never preserved insertion order.
                if got != want or _strict(got) != _strict(want):
                    fields_ok = False
            except codec.WebhookCredentialStorageError as failure:
                # Re-entry is right only for a seed that is malformed by the
                # independent rule above; a valid credential must deliver.
                if failure.code != codec.ErrorCode.NEEDS_REENTRY or not malformed:
                    fields_ok = False
                    continue
                out["needs_reentry_fields"] += 1
                try:
                    got = codec.recover_for_migration(
                        ctx, storage_version=row["credential_storage_version"], ciphertext=blob)
                except codec.WebhookCredentialStorageError:
                    fields_ok = False
                    continue
                if _strict(got) != _strict(spec[field]):
                    fields_ok = False
        if fields_ok:
            out["decrypted_matched"] += 1
        else:
            # The ciphertext does not read back the current value (damaged or
            # stale). The row is still readable while its plaintext is kept.
            stale.append(rid)
            if not (plain and rid not in plain_mismatched):
                mismatched.append(rid)
    return dict(seeded=len(seeded), plaintext_columns_present=plain, plaintext_columns=plain_cols,
                encrypted_columns_present=enc,
                missing_ids=sorted(missing), mismatched_ids=sorted(mismatched),
                plaintext_mismatched_ids=sorted(plain_mismatched), ciphertext_not_current_ids=sorted(stale),
                missing_address_rows=sum(1 for r in rows.values() if r["url"] == "https://webhook-address-missing.invalid/"),
                **out)


def agents(extra):
    seeded = {r["id"]: r for r in synthetic.agents()}
    for item in extra.get("agents", []):
        seeded[item["id"]] = dict(id=item["id"], api_key=synthetic.old_writer_secret("b", item["name"], item["seq"]))
    cols = _columns("simulate_agent_definition")
    plain = "api_key" in cols
    enc = "encrypted_api_key" in cols
    rows = _rows("simulate_agent_definition", (["api_key"] if plain else []) + (["encrypted_api_key"] if enc else []), seeded)
    out = Counter()
    missing, mismatched, plain_kept = [], [], []
    for rid, spec in seeded.items():
        row = rows.get(rid)
        if row is None:
            missing.append(rid)
            continue
        out["rows"] += 1
        want = spec["api_key"]
        legacy = row.get("api_key") if plain else None
        out["plaintext_exact"] += int(plain and legacy == want and type(legacy) is type(want))
        if plain and legacy not in (None, ""):
            out["plaintext_present"] += 1
            out["plaintext_matched"] += int(legacy == want)
            plain_kept.append(rid)
        stored = row.get("encrypted_api_key") if enc else None
        if want in (None, ""):
            # No key: v1.59.1 stored NULL or ""; TO stores NULL (both mean none).
            ok = stored in (None, "") and legacy in (None, "")
            out["no_key_rows"] += 1
        else:
            decrypted = False
            if stored not in (None, ""):
                from simulate.services.agent_api_key_storage import decrypt_api_key

                try:
                    decrypted = decrypt_api_key(stored) == want
                except ValueError:
                    out["undecryptable"] += 1
                out["decrypted_matched"] += int(decrypted)
            else:
                out["not_encrypted"] += 1
            # Readable: decrypts to the seed, or the seed is still in plaintext.
            ok = decrypted or (plain and legacy == want)
        if ok:
            out["matched"] += 1
        else:
            mismatched.append(rid)
    return dict(seeded=len(seeded), plaintext_columns_present=plain, encrypted_columns_present=enc,
                missing_ids=sorted(missing), mismatched_ids=sorted(mismatched),
                plaintext_rows=len(plain_kept), **out)


def org_configs(expect_clear=False):
    seeded = {r["id"]: r for r in synthetic.org_configs()}
    fields = ["cache", "a2a", "audit", "alerting", "mcp"]
    rows = _rows("agentcc_org_config", fields, seeded)
    out = Counter()
    missing, mismatched = [], []
    by_migration = Counter()
    for rid, spec in seeded.items():
        row = rows.get(rid)
        if row is None:
            missing.append(rid)
            continue
        for field, path, value, expectation, migration in spec["leaves"]:
            out["leaves"] += 1
            try:
                stored = synthetic.get_path(_json(row[field]), path)
            except (KeyError, IndexError, TypeError):
                if expectation == "vault" and not expect_clear:
                    # Removed from the config by prism.0056 (outside A-C). The
                    # vault copy is NOT read back here: not counted as matched.
                    out["removed_from_config_by_0056"] += 1
                    out["vault_value_left_in_config_clear"] += int(value in json.dumps(_json(row[field]), ensure_ascii=False))
                    continue
                mismatched.append(f"{rid}:{field}.{'.'.join(map(str, path))}:absent")
                continue
            if expect_clear or expectation == "unchanged":
                ok = stored == value
                out["clear_kept"] += int(ok and stored == value)
            else:
                from agentcc.services import org_config_secrets as secrets

                kind, clear = secrets._read_stored(stored)
                ok = kind == secrets.CIPHERTEXT and clear == value
                out["clear_leaves" if kind == secrets.CLEAR else "decrypted_leaves"] += int(kind != secrets.UNREADABLE)
                out["unreadable_leaves"] += int(kind == secrets.UNREADABLE)
            if ok:
                out["matched"] += 1
                by_migration[migration] += 1
            else:
                mismatched.append(f"{rid}:{field}.{'.'.join(map(str, path))}")
    return dict(seeded_rows=len(seeded), seeded_leaves=sum(len(r["leaves"]) for r in seeded.values()),
                missing_ids=sorted(missing), mismatched=sorted(mismatched),
                matched_by_migration=dict(sorted(by_migration.items())), **out)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--writes", default="")
    parser.add_argument("--chains", default="A,B,C")
    parser.add_argument("--expect-clear", action="store_true")
    args = parser.parse_args()
    extra = json.load(open(args.writes)) if args.writes else {}
    chains = args.chains.split(",")
    result = {}
    if "A" in chains:
        result["A"] = webhooks(extra)
    if "B" in chains:
        result["B"] = agents(extra)
    if "C" in chains:
        result["C"] = org_configs(args.expect_clear)
    print("QUAL-READBACK " + json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
