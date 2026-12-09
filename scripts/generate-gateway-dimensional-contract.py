#!/usr/bin/env python3
"""Generate the opt-in dimensional settlement contract; run on staging only.

No v1 producer/consumer or model offer changes. The new seam remains unconnected
until the drain supports this version and provider unit contracts are qualified.
"""
import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "api_contracts/gateway/examples/managed-settlement-v2.schema.json"


# A managed tool settlement (kind spend, product tool): the golden example of the additive tool fields.
# The contract goldens directory pairs every example file with a schema, so it lives in the schema's "examples".
TOOL_EXAMPLE = {
    "agent_id": "researcher",
    "agent_run_id": "run_R2",
    "api_key_id": "key-1",
    "attempts": "[{\"attempt_id\":\"req_01JD8Z3K4M5N6P7Q8R9T.1\",\"kind\":\"primary\",\"provider\":\"exa\",\"model\":\"search/exa.search.neural\",\"credential_type\":\"managed\",\"upstream_micros\":50000,\"billed_micros\":50000,\"outcome\":\"success\"}]",
    "billed_micros": "50000",
    "catalog_snapshot_id": "card:search/exa",
    "charge_state": "priced",
    "cost_source": "price_card",
    "dimension": "search",
    "dimensions": "{\"contract\":\"tool-v1\",\"model\":\"exa.search.neural\",\"endpoint\":\"capability:search:exa\",\"snapshot\":\"card:search/exa\",\"state\":\"measured\",\"lines\":[]}",
    "endpoint_id": "capability:search:exa",
    "generation_id": "req_01JD8Z3K4M5N6P7Q8R9T",
    "hold_micros": "70000",
    "idempotency_key": "tool:req_01JD8Z3K4M5N6P7Q8R9T.1",
    "kind": "spend",
    "landed_micros": "51600",
    "markup_bps": "0",
    "markup_micros": "0",
    "model": "exa.search.neural",
    "org_id": "0b7c1e52-4f3a-4d0e-9b8a-2a7d6c5e4f31",
    "platform_loss_micros": "0",
    "policy_version": "terms:2026-10-16",
    "processing_fee_bps": "320",
    "product": "tool",
    "provider": "exa",
    "quantity": "10.000000",
    "request_id": "req_01JD8Z3K4M5N6P7Q8R9T.1",
    "served_upstream_provider": "",
    "ts_ms": "1792056612419",
    "unit": "result",
    "upstream_fee_bps": "0",
    "upstream_key_id": "",
    "upstream_micros": "50000",
    "usage_estimated": "0",
    "v": "2"
}


def rendered():
    schema = json.loads((DEST.parent / "managed-settlement-v1.schema.json").read_text())
    schema["$id"] = schema["$id"].replace("v1", "v2")
    schema["title"] = "managed-settlement-v2"
    schema["description"] = (
        "Opt-in dimensional outbox contract. All v1 fields retain their meaning. "
        "dimensions is compact JSON; missing quantity means unknown, never zero. "
        "estimated_bound is a conservative charge, not measured provider cost. "
        "Do not enable a producer until the consumer supports v2."
    )
    schema["properties"]["v"] = {"const": "2"}
    schema["required"].append("dimensions")
    schema["properties"]["dimensions"] = {
        "type": "string", "contentMediaType": "application/json",
        "contentSchema": {"$ref": "#/$defs/DimensionalReceipt"},
    }
    decimal = {"type": "string", "maxLength": 64, "pattern": r"^(0|[1-9][0-9]*)(\.[0-9]+)?$"}
    # Additive optional fields of a managed tool settlement (the existing spend kind with
    # product "tool"); a model record never carries them. usd_per_unit is amount / quantity.
    schema["examples"] = [TOOL_EXAMPLE]
    schema["properties"]["idempotency_key"]["description"] = (
        "Internal-service path: the validated Idempotency-Key, scoped by org_id with a 24-hour deduplication TTL. "
        "Tool records (product tool): tool:<attempt id>, one per tool call, the same on every replay; the drain "
        "keys it as source_kind=tool_call and must not apply the 24-hour window to it, so a dead-letter replay "
        "books once. Omitted on every other path."
    )
    schema["properties"].update({
        "product": {"type": "string", "minLength": 1, "maxLength": 16,
                    "description": "Set to tool on a managed tool settlement; omitted on model records."},
        "dimension": {"type": "string", "minLength": 1, "maxLength": 30,
                      "description": "The tool capability (search, fetch, ...). Tool records only."},
        "quantity": {"type": "string", "pattern": r"^[0-9]+(\.[0-9]{1,6})?$",
                     "description": "Units priced, decimal(20,6). Tool records only; usd_per_unit is billed_micros / quantity."},
        "unit": {"type": "string", "minLength": 1, "maxLength": 32,
                 "description": "The SKU's unit of quantity. Tool records only."},
        "charge_state": {"enum": ["priced", "price_unknown", "byo"],
                         "description": "Tool records only. A BYOK call writes no record, or a zero byo record."},
        "platform_loss_micros": {"$ref": "#/$defs/Micros",
                                 "description": "What the vendor charged above the hold: settled at the hold, never billed."},
    })
    schema["$defs"]["DimensionalReceipt"] = {
        "type": "object", "additionalProperties": False,
        "required": ["contract", "model", "endpoint", "snapshot", "state", "lines"],
        "properties": {
            **{k: {"type": "string", "minLength": 1} for k in ["contract", "model", "endpoint", "snapshot"]},
            "state": {"enum": ["measured", "estimated_bound", "provider_total", "estimated_pending_reconciliation"]},
            "inclusive_attempts": {"type": "array", "minItems": 1, "maxItems": 16, "items": {"$ref": "#/$defs/InclusiveAttempt"}},
            "provider_total_usd": decimal,
            "lines": {"type": "array", "minItems": 0, "maxItems": 11, "items": {"$ref": "#/$defs/DimensionalLine"}},
        },
    }
    schema["$defs"]["DimensionalLine"] = {
        "type": "object", "additionalProperties": False,
        "required": ["unit", "rate_usd", "cap", "estimated", "covered_by_total"],
        "properties": {
            "unit": {"enum": ["uncached_input_token", "cache_read_token", "cache_write_token", "text_output_token", "reasoning_token", "input_image", "output_image", "song", "clip", "search_query", "request"]},
            "rate_usd": decimal,
            "cap": {"type": "integer", "minimum": 0, "maximum": 1000000000},
            "quantity": {"type": "integer", "minimum": 0, "maximum": 1000000000},
            "estimated": {"type": "boolean"},
            "covered_by_total": {"type": "boolean"},
        },
    }
    schema["$defs"]["InclusiveAttempt"] = {
        "type": "object", "additionalProperties": False,
        "required": ["attempt_id", "model", "served_model", "generation_id", "hold_micros", "upstream_micros", "billed_micros", "estimated"],
        "properties": {
            **{k: {"type": "string"} for k in ["attempt_id", "model", "served_model", "generation_id", "anomaly", "provider_total_usd"]},
            **{k: {"type": "integer", "minimum": 0} for k in ["hold_micros", "upstream_micros", "billed_micros"]},
            "estimated": {"type": "boolean"},
        },
    }
    return json.dumps(schema, indent=2) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    content = rendered()
    if args.check:
        # The repository's mandatory pre-commit hook formats JSON with
        # Prettier. Compare the contract, not whitespace introduced by it.
        if not DEST.exists() or json.loads(DEST.read_text()) != json.loads(content):
            raise SystemExit("dimensional contract is stale; regenerate on staging")
        print("dimensional contract current")
    else:
        DEST.write_text(content)
        print("generated dimensional contract")


if __name__ == "__main__":
    main()
