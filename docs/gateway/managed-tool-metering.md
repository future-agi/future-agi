# Managed tool metering

A managed tool call (search, fetch, voice, ... served with FutureAGI's own vendor key) is metered into the managed-credit ledger. A BYOK call holds and settles nothing.

## What happens to one call

1. **Admission.** The request's units are checked against the SKU's bound (`max_units_per_call` on the price card; a unit-based default when the card declares none). Units over the bound, negative, NaN or infinite are refused `400 units_out_of_bounds` before any hold.
2. **Hold.** First the call passes the managed spend guard, as a managed model call does: `402 managed_spend_paused` while the org's managed spend is paused, `429 managed_spend_velocity` over a spend cap of the org or its key. Then the card's worst case for the requested units is held in the org's managed credit before any upstream I/O. The hold's TTL is the larger of `managed.hold_ttl` and the capability's vendor timeout plus one minute, so a slow call still settles against a live hold. No credit, no account, or no Redis is a refusal (`402` / `503 managed_billing_unavailable`), never an unbilled call.
3. **Dispatch.** A call cancelled between the hold and the vendor never reached it and is voided. Once the vendor has been sent the call it is never voided for want of evidence.
4. **Settle, once.** From the vendor's reported units or cost when it sent them; otherwise from the admitted estimate (`usage_estimated: 1`). An adapter panic, or a vendor that never answered, settles at the estimate (a `free_on_failure` SKU estimates $0). Only a vendor that answered with a failure it does not bill voids the hold.

**Settle never exceeds the hold.** A vendor cost above the hold settles _at_ the hold; the difference is written as `platform_loss_micros` on the record and is never billed to the org.

## The record

A tool settlement is the existing managed spend record (`managed-settlement-v2`, kind `spend`), with the additive fields `product` (`tool`), `dimension` (the capability), `quantity` and `unit`, `charge_state` (`priced`, `price_unknown`, `byo`) and `platform_loss_micros`. `provider` is the vendor and `model` is the SKU. `idempotency_key` is `tool:<attempt id>`: unique per tool call (one request can carry one model spend and several tool spends), derived only from the gateway's attempt id, and the same on every replay. `catalog_snapshot_id` and `policy_version` name the price card and its terms version. The record is built once, so a re-send is byte-identical (same id, amount and `ts_ms`). See the `examples` entry of `api_contracts/gateway/examples/managed-settlement-v2.schema.json`.

The request log's metadata carries `tool_capability`, `tool_vendor`, `tool_sku`, `tool_units`, `tool_cost_usd`, `tool_cost_source`, `tool_credential_type`, `tool_hold_id` and `tool_settlement_id`. Never a key or a payload.

## Configuration

| Key                                       | Default                                  | Meaning                                                                                                                                                                                                                 |
| ----------------------------------------- | ---------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `managed.tool_markup_percent`             | `0`                                      | Markup on the card's vendor list price. `-1` inherits `managed.markup_percent`.                                                                                                                                         |
| `managed.tool_settlement_emit`            | `true`                                   | When `false`, a managed tool call is refused `503 managed_capability_unavailable` (`reason: settlement_emit_disabled`), never served unbilled.                                                                          |
| `tools.managed.enabled`                   | `true`                                   | The org's switch for managed tools. Set `false` to turn them off. Do not set `tools.managed.workspaces` yet: with an override for any workspace, the gateway refuses managed tools for every normal API key of the org. |
| `tools.capabilities.<capability>.enabled` | on when the capability has a priced card | Set `false` to turn a capability off (`capability_not_enabled`). A capability with no priced card stays off unless set `true`.                                                                                          |

## Redis requirement

The settlement outbox and its dead-letter keys (`mc:{<org>}:outbox`, `mc:{<org>}:dead`) must never be evicted. Run the settlement Redis with `maxmemory-policy noeviction`. At start-up the gateway reads the policy and warns when it is `allkeys-*`; a Redis that denies `CONFIG GET` is not warned about, so confirm the policy yourself.

The settlement drain reads the outbox from `AGENTCC_BILLING_REDIS_URL`. When it is unset, the drain falls back to the shared `REDIS_URL` (the default single-host install) and logs `managed_settlement_billing_redis_unconfigured_fallback`. Set `AGENTCC_BILLING_REDIS_REQUIRED=true` to refuse that fallback. A billing URL that points at the same Redis as `REDIS_URL` is refused unless `AGENTCC_BILLING_REDIS_ALLOW_SHARED=true`.

Each drain run checks the billing Redis policy. A dedicated billing Redis (or any billing Redis when `AGENTCC_BILLING_REDIS_REQUIRED=true`) that is not `noeviction` stops the run with `managed_settlement_redis_evictable` (`billing_redis=dedicated`), and nothing settles until the policy is fixed. On the shared fallback, whose Redis also holds caches and evicts by design, the drain logs the same event at error level (`billing_redis=shared`, at most once every 15 minutes) and keeps settling. Move billing to a dedicated `noeviction` Redis to remove that risk.

Until the drain (outbox to the Django ledger) is live, tool records land in the dead-letter stream. They are not lost: operators replay them with `retry_managed_dead_letter`, and the drain keys each one by its `idempotency_key` (`source_kind=tool_call`), so a replay books once on the Django side (that guarantee lives in the drain, not in this gateway). The hot-path Redis hold enforces the hard cap regardless of the drain, so turning metering on never serves above the cap.

**Stop rule.** If a replay could double-book on the gateway side, managed tools must stay off. On the gateway a hold id settles at most once (a second settle of the same hold writes nothing), and the idempotency key is derived from the attempt, so a replay cannot book twice.
