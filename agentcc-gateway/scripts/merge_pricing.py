"""Merges the LiteLLM pricing file and models.dev into the bundled catalogue.

Called by update-litellm-pricing.sh. LiteLLM is the primary source. models.dev
only fills the models LiteLLM does not list. pricing_corrections.json goes on
last: the rows and fields a vendor's own page states and LiteLLM lacks or has wrong.

No refresh takes a name or a price away: what a customer pins today stays priced.
"""
import datetime
import json
import os
import sys

CORRECTIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pricing_corrections.json")

MODELS_DEV_SOURCE = "models.dev"

# models.dev provider ID -> (catalogue key prefix, litellm_provider, mode).
# Add a row only for a provider the gateway supports.
PROVIDERS = {
    "perplexity-agent": ("perplexity/", "perplexity", "responses"),
    "google": ("gemini/", "gemini", "chat"),
    "google-vertex": ("vertex_ai/", "vertex_ai", "chat"),
}

# models.dev cost field -> catalogue field. Its prices are USD per M tokens.
# A model with any other cost field (a context tier, cache writes) is skipped:
# the catalogue would price it at the base rate and under-charge.
COSTS = {
    "input": "input_cost_per_token",
    "output": "output_cost_per_token",
    "cache_read": "cache_read_input_token_cost",
}

# What the gateway (modeldb/litellm.go) and the collector read of an entry besides
# its prices. Nothing else is written: with all of LiteLLM's fields the file is over
# the size that the repository takes.
FIELDS = {
    "alias_of",
    "audited",
    "deprecation_date",
    "litellm_provider",
    "max_input_tokens",
    "max_output_tokens",
    "max_tokens",
    "mode",
    "source",
    "supported_regions",
    "supports_audio_input",
    "supports_audio_output",
    "supports_function_calling",
    "supports_parallel_function_calling",
    "supports_pdf_input",
    "supports_prompt_caching",
    "supports_reasoning",
    "supports_response_schema",
    "supports_system_messages",
    "supports_vision",
}

# The rates of a price tier that an entry also has as base rates.
TIER_RATES = (
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_token_cost",
    "cache_creation_input_token_cost",
)


def per_token(usd_per_million):
    return usd_per_million / 1_000_000


def convert(models_dev):
    """Returns ({catalogue key: entry}, skipped count) for the mapped providers."""
    entries, skipped = {}, 0
    for provider_id, (prefix, provider, mode) in PROVIDERS.items():
        for model_id, model in models_dev.get(provider_id, {}).get("models", {}).items():
            cost = model.get("cost", {})
            if not cost.get("input") or set(cost) - set(COSTS):
                skipped += 1
                continue
            entry = {"litellm_provider": provider, "mode": mode}
            if model.get("type") == "embedding":
                entry["mode"] = "embedding"
            for field, key in COSTS.items():
                if cost.get(field):
                    entry[key] = per_token(cost[field])
            limit = model.get("limit", {})
            if limit.get("context"):
                entry["max_input_tokens"] = limit["context"]
            if limit.get("output") and entry["mode"] != "embedding":
                entry["max_output_tokens"] = limit["output"]
            # Only a true flag is stated. A flag that says no makes the gateway refuse the request.
            if model.get("tool_call"):
                entry["supports_function_calling"] = True
            if model.get("reasoning"):
                entry["supports_reasoning"] = True
            if "image" in model.get("modalities", {}).get("input", []):
                entry["supports_vision"] = True
            entry["source"] = MODELS_DEV_SOURCE
            entries[prefix + model_id] = entry
    return entries, skipped


def is_models_dev(entry):
    return isinstance(entry, dict) and entry.get("source") == MODELS_DEV_SOURCE


def readable(upstream):
    """Upstream's entries with the prices where the gateway and the collector read them.

    Upstream lists some models only as another name of an entry (alias_of), and
    some with tiered_pricing alone. The first gets the entry it names. The second
    gets the rates of the tier that begins at 0 as its base rates.
    """
    out = {}
    for key, entry in upstream.items():
        if isinstance(entry, dict) and set(entry) == {"alias_of"}:
            target = upstream.get(entry["alias_of"])
            if isinstance(target, dict) and "alias_of" not in target:
                entry = target
        if isinstance(entry, dict):
            entry = dict(entry)
            tiers = entry.get("tiered_pricing") or [{}]
            if (tiers[0].get("range") or [None])[0] == 0 and entry.get("input_cost_per_token") is None:
                for field in TIER_RATES:
                    if tiers[0].get(field) is not None and entry.get(field) is None:
                        entry[field] = tiers[0][field]
        out[key] = entry
    return out


def correct(merged, corrections):
    """Lays the corrections over merged, field by field. null takes a field away.

    Every correction names the page it was read from in "source".
    """
    for key, fields in corrections.items():
        if not fields.get("source"):
            raise ValueError(f"{key}: a correction needs its source")
        entry = dict(merged.get(key, {}))
        for field, value in fields.items():
            if value is None:
                entry.pop(field, None)
            elif field != "source" or "source" not in entry:
                entry[field] = value
        merged[key] = entry


def merge(upstream, current, models_dev, corrections=None):
    """Returns (merged catalogue, counts per source).

    Upstream wins on every key it has, except where corrections says otherwise.
    A current entry that no source has any more is kept.
    """
    merged = readable(upstream)
    own = {k: v for k, v in current.items() if not is_models_dev(v)}

    kept = [k for k in own if k not in merged]
    for k in kept:
        merged[k] = own[k]

    # Upstream also drops capability flags from entries it keeps. The gateway
    # refuses tools, vision or json_schema for a model whose flag says no, so a
    # flag the current file states as true is carried forward.
    carried = 0
    for k, entry in merged.items():
        old = own.get(k)
        if not isinstance(old, dict) or not isinstance(entry, dict):
            continue
        for flag, value in old.items():
            if flag.startswith("supports_") and value is True and flag not in entry:
                entry[flag] = True
                carried += 1
        # Without a mode a speech model reads as a chat model with no token price.
        if old.get("mode") and not entry.get("mode"):
            entry["mode"] = old["mode"]

    added, skipped = convert(models_dev)
    filled = {k: v for k, v in added.items() if k not in merged}
    merged.update(filled)
    gone = {k: v for k, v in current.items() if k not in merged}
    merged.update(gone)
    correct(merged, corrections or {})
    counts = {
        "upstream": len(upstream),
        "kept": len(kept) + len(gone),
        "corrected": len(corrections or {}),
        "models.dev": len(filled),
        "models.dev skipped": skipped,
        "flags carried": carried,
    }
    return merged, counts


def is_read(field, value):
    """A price can stand at any depth: one that is not zero says the model is not free."""
    return field in FIELDS or "cost" in field or "_cost_" in json.dumps(value)


def in_order_of(current, merged):
    """Returns merged with the names and fields in the order current has them and new
    ones last, so that the diff of a refresh shows only what changed."""

    def ordered(old, new):
        return [k for k in old if k in new] + [k for k in new if k not in old]

    out = {}
    for key in ordered(current, merged):
        entry, old = merged[key], current.get(key)
        if isinstance(entry, dict):
            entry = {f: entry[f] for f in ordered(old if isinstance(old, dict) else {}, entry) if is_read(f, entry[f])}
        out[key] = entry
    return out


def write(path, entries):
    """Writes one line for each model."""
    lines = [f"  {json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}" for k, v in entries.items()]
    with open(path, "w") as f:
        f.write("{\n" + ",\n".join(lines) + "\n}\n")


def main(upstream_path, models_dev_path, dest, *copies):
    with open(upstream_path) as f:
        upstream = json.load(f)
    with open(models_dev_path) as f:
        models_dev = json.load(f)
    with open(dest) as f:
        current = json.load(f)
    with open(CORRECTIONS) as f:
        corrections = json.load(f)["entries"]
    merged, counts = merge(upstream, current, models_dev, corrections)
    # The edition: a gateway takes no price of its own model from an older one.
    # It stands in LiteLLM's documentation entry, which no loader reads as a model.
    audited = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    merged["sample_spec"] = {"audited": audited}
    lost = sorted(set(current) - set(merged))
    if lost:
        sys.exit(f"not written: {len(lost)} names of the current file are missing: {lost[:10]}")
    entries = in_order_of(current, merged)
    for path in (dest, *copies):
        write(path, entries)
    print(
        f"{len(merged)} entries: {counts['upstream']} from litellm, "
        f"{counts['models.dev']} from models.dev ({counts['models.dev skipped']} skipped), "
        f"{counts['kept']} kept that upstream dropped, "
        f"{counts['flags carried']} capability flags carried forward, "
        f"{counts['corrected']} corrected from a vendor's page. "
        f"Set BundledPricingAuditedDate in internal/modeldb/litellm.go to {audited}"
    )


if __name__ == "__main__":
    main(*sys.argv[1:])
