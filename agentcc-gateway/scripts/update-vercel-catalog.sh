#!/usr/bin/env bash
# scripts/update-vercel-catalog.sh
# Refreshes the Vercel AI Gateway model snapshot bundled with the gateway,
# trimmed to the fields internal/catalog/sources/vercel.go reads:
#
#   internal/catalog/sources/vercel_snapshot.json  GET /v1/models
#
# The gateway re-fetches the model list at runtime (managed.catalog_refresh);
# the snapshot covers boot and outages and carries the time it was fetched, so
# a gateway serving it reports its real age.
#
# Run by hand. Makes one outbound GET to Vercel AI Gateway's public model list:
# no key is sent, nothing is written upstream. Tests never run it.
#
# Environment:
#   VERCEL_AI_GATEWAY_BASE  default https://ai-gateway.vercel.sh/v1
set -euo pipefail

cd "$(dirname "$0")/.."

python3 -I - "${VERCEL_AI_GATEWAY_BASE:-https://ai-gateway.vercel.sh/v1}" <<'PY'
import json, sys, time, urllib.error, urllib.request
from datetime import datetime, timezone

base = sys.argv[1].rstrip("/")
DEST = "internal/catalog/sources/vercel_snapshot.json"
SCALAR_KEYS = (
    "input",
    "output",
    "input_cache_read",
    "input_cache_write",
    "image",
    "web_search",
    "request",
)
TIER_KEYS = (
    "input_tiers",
    "output_tiers",
    "input_cache_read_tiers",
    "input_cache_write_tiers",
)

def fetch_models(url):
    for attempt in range(4):
        req = urllib.request.Request(url, headers={"User-Agent": "agentcc-catalog-update"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(2 ** attempt)
                continue
            raise
        except urllib.error.URLError:
            time.sleep(2 ** attempt)
    raise RuntimeError("GET %s: retries exhausted" % url)

def trim_tiers(raw):
    if not isinstance(raw, list):
        return None
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        t = {}
        if "cost" in item:
            t["cost"] = item["cost"]
        if "min" in item:
            t["min"] = item["min"]
        if "max" in item:
            t["max"] = item["max"]
        out.append(t)
    return out

def trim_pricing(p):
    if not isinstance(p, dict):
        return None
    out = {}
    for k in SCALAR_KEYS:
        if k in p and p[k] is not None:
            out[k] = p[k]
    for k in TIER_KEYS:
        if k in p and p[k] is not None:
            trimmed = trim_tiers(p[k])
            if trimmed is not None:
                out[k] = trimmed
    return out if out else None

def reconcile_no_training(model_val, endpoints):
    val = str(model_val).strip().lower() if isinstance(model_val, str) else ""
    if val not in ("all", "some", "none"):
        val = ""
    if not endpoints:
        return val
    total = len(endpoints)
    nt_true = sum(1 for ep in endpoints if ep.get("has_no_training") is True)
    if nt_true == 0:
        return "none"
    if val == "none":
        return "none"
    if nt_true == total and val in ("all", ""):
        return "all"
    return "some"

source_url = base + "/models"
endpoints_url = base + "/models/endpoints"
fetched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
print("Downloading the Vercel AI Gateway model list from %s..." % source_url)
payload = fetch_models(source_url)
print("Downloading model endpoints from %s..." % endpoints_url)
ep_payload = fetch_models(endpoints_url)
endpoints_by_model = {}
for ep in ep_payload.get("data") or []:
    mid = ep.get("model_id")
    if mid:
        endpoints_by_model.setdefault(mid, []).append(ep)
models = payload.get("data") or []
keep = []
for m in models:
    mid = m.get("id") or ""
    if not mid or mid.lower().startswith("vercel/"):
        continue
    entry = {
        "id": m["id"],
        "name": m.get("name"),
        "description": (m.get("description") or "")[:280],
        "created": m.get("created"),
        "owned_by": m.get("owned_by"),
        "type": m.get("type"),
        "context_window": m.get("context_window"),
        "max_tokens": m.get("max_tokens"),
    }
    no_training = reconcile_no_training(m.get("no_training"), endpoints_by_model.get(m["id"]))
    if no_training:
        entry["no_training"] = no_training
    if m.get("modalities"):
        mod = m["modalities"]
        entry["modalities"] = {
            "input": mod.get("input") or [],
            "output": mod.get("output") or [],
        }
    if m.get("supported_parameters"):
        entry["supported_parameters"] = m["supported_parameters"]
    pricing = trim_pricing(m.get("pricing"))
    if pricing is not None:
        entry["pricing"] = pricing
    keep.append(entry)

keep.sort(key=lambda x: x["id"])
doc = {"fetched_at": fetched_at, "source_url": source_url, "data": keep}
with open(DEST, "w", encoding="utf-8") as f:
    f.write(json.dumps(doc, separators=(",", ":")) + "\n")
print("Saved %s (%d models)" % (DEST, len(keep)))
PY
