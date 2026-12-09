"""Synthetic seed for the FA v1.59.1 -> FINAL migration qualification.

Pure Python, no Django: imported by the FROM-tree seeder, the TO-tree
readback and the pytest driver, so all three agree on every row id and value
without any value being written to disk or printed. Every non-empty value
contains the run marker (``QUAL_MARKER``, random per run) so the logs and the
RESULT can be marker-scanned; reports carry counts and row ids only.
"""

import os
import uuid

NAMESPACE = uuid.UUID("5d0f6b7e-9a51-4c38-8d0e-6a3f2b1c0a77")
ORGS = ("org-1", "org-2")
BULK_ROWS = 260  # crosses the 250-row batch of 0076/0077 and 0103
SECRET_MAX = 255  # AgentccWebhook.secret and AgentDefinition.api_key max_length
URL_MAX = 2048  # AgentccWebhook.url max_length


def marker():
    value = os.environ.get("QUAL_MARKER", "")
    if len(value) < 16:
        raise RuntimeError("QUAL_MARKER must be set (16+ chars) for the qualification seed")
    return value


def row_id(kind, name):
    return str(uuid.uuid5(NAMESPACE, f"{kind}:{name}"))


def org_id(org):
    return row_id("org", org)


def workspace_id(org):
    return row_id("workspace", org)


def _fill(prefix, length):
    return (prefix + "-" + "x" * length)[:length]


# --- chain A: agentcc_webhook (secret CharField(255), headers JSON) ---------


def webhooks():
    m = marker()
    rows = []
    for org in ORGS:
        rows += [
            dict(name=f"{org}-basic", org=org, url=f"https://hooks.example.com/{org}/basic",
                 secret=f"{m}-a-secret-{org}", headers={"Authorization": f"Bearer {m}-a-hdr-{org}", "X-Plain": "v"}),
            dict(name=f"{org}-empty", org=org, url=f"https://hooks.example.com/{org}/empty",
                 secret="", headers={}),
            dict(name=f"{org}-unicode", org=org, url=f"https://hooks.example.com/{org}/ünïcode",
                 secret=f"ключ-{m}-秘密-{org}", headers={"X-Ключ": f"{m}-значение-{org}-🔑"}),
            dict(name=f"{org}-maxlen", org=org, url=_fill(f"https://hooks.example.com/{org}/max", URL_MAX),
                 secret=_fill(f"{m}-a-max-{org}", SECRET_MAX),
                 headers={"X-Max": _fill(f"{m}-a-hmax-{org}", 8192)}),
            dict(name=f"{org}-pairs", org=org, url=f"https://hooks.example.com/{org}/pairs",
                 secret=f"{m}-a-pairs-{org}", headers=[["X-Pair", f"{m}-a-pair-{org}"], ["X-Two", "2"]]),
            dict(name=f"{org}-nullvalue", org=org, url=f"https://hooks.example.com/{org}/nullvalue",
                 secret=f"{m}-a-nv-{org}", headers={"X-Null": None, "X-Num": 7}),
            dict(name=f"{org}-noaddress", org=org, url="",
                 secret=f"{m}-a-noaddr-{org}", headers={"X-Token": f"{m}-a-noaddr-hdr-{org}"}),
            dict(name=f"{org}-preserved", org=org, url=f"https://hooks.example.com/{org}/preserved",
                 secret=f"{m}-a-pres-{org}", headers=f"{m}-a-pres-hdr-{org}"),
            dict(name=f"{org}-deleted", org=org, url=f"https://hooks.example.com/{org}/deleted",
                 secret=f"{m}-a-del-{org}", headers={"X-Del": f"{m}-a-del-hdr-{org}"}, deleted=True),
        ]
    for n in range(BULK_ROWS):
        org = ORGS[n % 2]
        rows.append(dict(name=f"{org}-bulk-{n:04d}", org=org, url=f"https://hooks.example.com/{org}/b{n}",
                         secret=f"{m}-a-bulk-{n}", headers={"X-Bulk": f"{m}-a-bulkh-{n}"}))
    for row in rows:
        row["id"] = row_id("webhook", row["name"])
    return rows


# --- chain B: simulate_agent_definition.api_key (CharField(255), null) -------


def agents():
    m = marker()
    rows = []
    for org in ORGS:
        rows += [
            dict(name=f"{org}-basic", org=org, api_key=f"{m}-b-key-{org}"),
            dict(name=f"{org}-empty", org=org, api_key=""),
            dict(name=f"{org}-null", org=org, api_key=None),
            dict(name=f"{org}-unicode", org=org, api_key=f"ключ-{m}-秘密-{org}-🔑"),
            dict(name=f"{org}-maxlen", org=org, api_key=_fill(f"{m}-b-max-{org}", SECRET_MAX)),
            dict(name=f"{org}-encprefix", org=org, api_key=f"enc::{m}-b-looks-encrypted-{org}"),
            dict(name=f"{org}-deleted", org=org, api_key=f"{m}-b-del-{org}", deleted=True),
            dict(name=f"{org}-noworkspace", org=org, api_key=f"{m}-b-nows-{org}", workspace=False),
        ]
    for n in range(BULK_ROWS):
        rows.append(dict(name=f"bulk-{n:04d}", org=ORGS[n % 2], api_key=f"{m}-b-bulk-{n}"))
    for row in rows:
        row["id"] = row_id("agent", row["name"])
    return rows


# --- chain C: agentcc_org_config JSON leaves (0047, 0050, 0051) --------------
# Each leaf: (field, path, value, expectation). Paths are tuples of keys; the
# expectation is "encrypted" (an enc:: blob that decrypts to the value),
# "unchanged" (the stored value must equal the seeded one) or "vault" (moved
# out of the config by prism.0056; the config must not hold it in clear).


def org_config_leaves(org, version):
    m = marker()
    tag = f"{org}-v{version}"
    return [
        ("cache", ("redis", "password"), f"{m}-c-redis-{tag}", "encrypted", "0047"),
        ("cache", ("s3", "secret_access_key"), f"{m}-c-s3-{tag}", "encrypted", "0047"),
        ("cache", ("azure_blob", "connection_string"), f"{m}-c-azcs-{tag}", "encrypted", "0047"),
        ("cache", ("azure_blob", "sas_token"), f"ключ-{m}-c-azsas-{tag}-秘密", "encrypted", "0047"),
        ("cache", ("semantic", "qdrant", "api_key"), _fill(f"{m}-c-qdrant-{tag}", 4096), "encrypted", "0047"),
        ("cache", ("semantic", "weaviate", "api_key"), "", "unchanged", "0047"),
        ("cache", ("s3", "secretAccessKey"), f"{m}-c-s3alias-{tag}", "encrypted", "0050"),
        ("cache", ("azureBlob", "connectionString"), f"{m}-c-azalias-{tag}", "encrypted", "0050"),
        ("cache", ("azureBlob", "sasToken"), f"enc::{m}-c-looks-encrypted-{tag}", "encrypted", "0050"),
        ("cache", ("semantic", "pinecone", "apiKey"), f"{m}-c-pinealias-{tag}", "encrypted", "0050"),
        ("a2a", ("agents", "helper", "auth", "token"), f"{m}-c-a2a-{tag}", "encrypted", "0047"),
        ("audit", ("sinks", 0, "headers", "Authorization"), f"Bearer {m}-c-audit-{tag}", "encrypted", "0047"),
        ("alerting", ("channels", 0, "headers", "X-Alert-Token"), f"{m}-c-alerthdr-{tag}", "encrypted", "0047"),
        ("alerting", ("channels", 0, "url"), f"https://hooks.slack.com/services/T0/B0/{m}-c-slack-{tag}", "encrypted", "0051"),
        ("alerting", ("channels", 1, "url"), f"https://alerts.example.com/hook?token={m}-c-tok-{tag}", "encrypted", "0051"),
        ("alerting", ("channels", 2, "url"), "https://alerts.example.com/plain-hook", "unchanged", "0051"),
        # MCP leaves: 0047/0050 encrypt them, then prism.0056_mcp_secrets_to_vault
        # (outside A-C) moves them out of the config into AgentccMCPCredential.
        ("mcp", ("servers", "srv", "auth", "token"), f"{m}-c-mcp-{tag}", "vault", "0047"),
        ("mcp", ("managedTools", "credentials", "cred", "secret", "value"), f"{m}-c-mtalias-{tag}", "vault", "0050"),
    ]


def _skeleton(field):
    if field == "alerting":
        return {"channels": [
            {"type": "slack", "url": None, "headers": {}},
            {"type": "webhook", "url": None},
            {"type": "webhook", "url": None},
        ]}
    if field == "audit":
        return {"sinks": [{"type": "webhook", "url": "https://audit.example.com/sink", "headers": {}}]}
    return {}


def _put(node, path, value):
    for key in path[:-1]:
        if isinstance(node, list):
            node = node[key]
        else:
            node = node.setdefault(key, {})
    node[path[-1]] = value


def org_configs():
    rows = []
    for org in ORGS:
        for version, active, deleted in ((1, False, False), (2, True, False), (3, False, True)):
            leaves = org_config_leaves(org, version)
            fields = {}
            for field, path, value, _, _ in leaves:
                fields.setdefault(field, _skeleton(field))
                _put(fields[field], path, value)
            rows.append(dict(id=row_id("orgconfig", f"{org}-v{version}"), org=org, version=version,
                             is_active=active, deleted=deleted, fields=fields, leaves=leaves))
    return rows


def get_path(node, path):
    for key in path:
        node = node[key]
    return node


# --- old-writer rows (step 5): values are rebuilt from (name, seq) ----------


def old_writer_secret(chain, name, seq):
    return f"{marker()}-{chain}-oldwriter-{name}-{seq}"


def old_writer_headers(name, seq):
    return {"X-Old-Writer": f"{marker()}-a-oldwriter-hdr-{name}-{seq}"}
