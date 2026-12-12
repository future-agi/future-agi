# Specs waiting for their harness code

These specs arrived on this branch without parts of the `e2e/lib` harness they
import, so Playwright cannot load them. A file that fails to load also stops the
flow catalog check (`yarn catalog:check`) for every other flow. Until the
missing code lands, each spec is kept unchanged under a `.pending-lib` suffix,
which takes it out of Playwright's spec globs and out of the flow-id reader.

To bring one back, add what it is missing to `e2e/lib`, then rename it back
with `git mv <file>.pending-lib <file>`.

| Spec (now `*.spec.ts.pending-lib`) | Missing from `e2e/lib` |
|---|---|
| `flows/gateway/batch-jobs-as-org.spec.ts` | `POLL.GATEWAY_SYNC` (`state-probe`) |
| `flows/gateway/managed-catalog.spec.ts` | `MANAGED_SETTINGS` (`managed-mock`) |
| `flows/gateway/managed-optin-credits.spec.ts` | `MANAGED_SETTINGS` (`managed-mock`), `POLL.GATEWAY_SYNC` (`state-probe`) |
| `flows/gateway/one-key-future-agi-models.spec.ts` | `MANAGED_PROVIDER`, `MANAGED_SETTINGS` (`managed-mock`) |
| `flows/gateway/org-provider-failover.spec.ts` | `POLL.GATEWAY_SYNC` (`state-probe`) |
| `flows/gateway/settings-enforcement.spec.ts` | `POLL.GATEWAY_SYNC` (`state-probe`) |
| `flows/observe/collector-personal-key-lifecycle.spec.ts` | `sendTraceResult` (`otlp`) |
| `flows/walks/one-key-money.spec.ts` | `MANAGED_PROVIDER` (`managed-mock`); `profileFile` (`managed-mock`) through `walk/money` |
| `flows/walks/wallet-billing.spec.ts` | `profileFile` (`managed-mock`) through `walk/money` |
| `harness/census-result.spec.ts` | `scopeAttachment` (`scope-actors`) |
| `harness/collector-credentials.spec.ts` | `sendTraceResult` (`otlp`) |
| `harness/trace-hygiene-controls.spec.ts` | the `_traceHygiene` fixture (`scope-actors`) |
| `harness/walk-billing-projection.spec.ts` | `profileFile` (`managed-mock`) through `walk/billing` |
| `harness/walk-billing-wire-types.spec.ts` | `profileFile` (`managed-mock`) through `walk/billing` |
| `harness/walk-money.spec.ts` | `profileFile` (`managed-mock`) through `walk/credit-message` |

`lib/walk/credit-message.ts` imports `profileFile`, and `lib/walk/money.ts`,
`lib/walk/billing.ts` and `lib/walk/wallet-read.ts` depend on it. They stay as
they are; no remaining spec imports them.

Other files that name these specs by path still do. `harness/profile-compat.spec.ts`
lists `flows/gateway/settings-enforcement.spec.ts`, and `walks/vm/gate.sh` and
`walks/vm/hr-jrn-03.sh` run three of the harness specs. They need these specs
back, or new paths, before they can pass.
