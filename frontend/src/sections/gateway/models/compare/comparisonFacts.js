import { formatExactMoney } from "src/sections/common/format/money";
import { CAPABILITIES, formatTokenCount, hasOnlyRequestPrice } from "../catalog";
import { ACCESS, ACCESS_LABELS } from "../catalogRows";
import { hasInclusivePrice, inclusivePriceRows } from "../inclusivePricing";
import { perRequestPrices, pricingRows } from "../detail/modelFacts";
import { MANAGED_MODE_LABEL, OWN_KEY_LABEL } from "../../utils/providerLabel";

// One provider list price per model and dimension, in USD.
export const COMPARE_FIELDS = [
  ["input", "Input / 1M (provider list price)"],
  ["output", "Output / 1M (provider list price)"],
  ["otherPrices", "Other billing units / tiers"],
  ["context", "Context window"],
  ["maxOutput", "Max output"],
  ["capabilities", "Capabilities"],
  ["access", "Access"],
  ["catalogState", "Catalog route state"],
  ["health", "Observed route health"],
];
const known = (value, reason = "") => ({ value, reason });
const unknown = (reason) => known("—", reason);
const soldOnCredits = (row) => [ACCESS.MANAGED, ACCESS.BOTH].includes(row?.access);
const price = (value, reason) => value == null || formatExactMoney(value) === "—"
  ? unknown(reason) : known(formatExactMoney(value));

const ON_BALANCE = "Provider list price, drawn from your model usage balance.";
const NOT_ON_BALANCE = "Provider list price; with your own key, your provider bills you directly.";

function priceFacts(row) {
  const model = row.model || {};
  const sold = soldOnCredits(row);
  const unavailable = row.accessReason || "This model is not available on your model usage balance.";
  const routeNote = sold ? ON_BALANCE : NOT_ON_BALANCE;
  const inclusive = hasInclusivePrice(model);
  const unreliable = model.state === "blocked" || model.unpriced || model.stale_price ||
    (model.dynamic_price && !inclusive) || (model.inclusive_price && !inclusive);
  const reason = unreliable
    ? model.state_reason || "The catalog does not provide a current fixed quote for this model."
    : inclusive
      ? "Inclusive billing uses the stated units below, not a scalar token price."
      : hasOnlyRequestPrice(model)
        ? "This model is priced per request, not per token."
        : "This token price is not reported in the catalog.";
  const rates = !unreliable && !inclusive && !hasOnlyRequestPrice(model)
    ? pricingRows(model, { sold }) : [];
  const pick = (item) => item?.provider;
  const tokenPrice = (label) => {
    const rate = rates.find((item) => item.label === label);
    const result = price(pick(rate), reason);
    return result.value !== "—" ? { ...result, reason: routeNote } : result;
  };

  let otherPrices = unknown("No additional billing units or tiers are reported in the catalog.");
  const describe = (label, value, unit) => `${label}: ${value === "—" ? "—" : `${value}${unit}`}`;
  if (unreliable) otherPrices = unknown(reason);
  else if (inclusive) {
    const dimensions = inclusivePriceRows(model);
    otherPrices = dimensions.length
      ? known(dimensions.map((item) => describe(item.label,
        item.provider, ` / ${item.unit}`)).join("\n"),
      "Inclusive requests are billed from the usage the provider reports, not a sum of the quoted dimensions.")
      : unknown("This inclusive router has no fixed quote; requests are billed from the usage the provider reports.");
  } else {
    const extra = rates.filter((item) => !["Input", "Output"].includes(item.label))
      .map((item) => describe(item.label, formatExactMoney(pick(item)), " / 1M tokens"));
    perRequestPrices(model, { sold }).forEach((item) => {
      extra.push(describe(item.label, formatExactMoney(pick(item)), ""));
    });
    if (extra.length) otherPrices = known(extra.join("\n"), routeNote);
  }
  const facts = { input: tokenPrice("Input"), output: tokenPrice("Output"), otherPrices };
  if (!sold) {
    for (const key of ["input", "output"]) {
      if (facts[key].value !== "—") facts[key] = { ...facts[key], reason: `${unavailable} ${NOT_ON_BALANCE}` };
    }
  }
  return facts;
}

function accessFact(row) {
  const modes = [];
  if (soldOnCredits(row)) {
    modes.push(MANAGED_MODE_LABEL);
  }
  const verified = (row.providerAccessState ?? "ready") === "ready";
  if (verified && [ACCESS.OWN_KEY, ACCESS.BOTH].includes(row.access)) modes.push(OWN_KEY_LABEL);
  if (!verified) {
    const reason = "Own-key access is not verified. Try the provider read again in the catalog.";
    return modes.length ? known(modes.join(" + "), reason) : unknown(reason);
  }
  return modes.length
    ? known(modes.join(" + "), row.accessReason)
    : known(row.accessLabel || ACCESS_LABELS[ACCESS.NONE], row.accessReason);
}

// Only loaded catalog facts. Catalog state is NOT an observed-health verdict;
// opening this comparison never starts traffic queries or inference requests.
export function comparisonFacts(row) {
  if (!row) return Object.fromEntries(COMPARE_FIELDS.map(([key]) =>
    [key, unknown("This model is not in the loaded catalog. It may be unavailable in this gateway.")],
  ));
  const model = row.model || {};
  const caps = CAPABILITIES.filter((cap) => cap.test(model)).map((cap) => cap.label);
  const tokens = (value, name) => typeof value === "number" && value > 0 && Number.isFinite(value)
    ? known(`${formatTokenCount(value)} tokens`)
    : unknown(`The ${name} is not reported in the catalog.`);
  const states = { active: "Active", degraded: "Degraded", deprecated: "Deprecated", blocked: "Blocked" };
  return {
    ...priceFacts(row),
    context: tokens(row.context, "context window"),
    maxOutput: tokens(row.maxOutput, "maximum output"),
    capabilities: caps.length ? known(caps.join(", "), "Only capabilities listed in the catalog are shown.")
      : unknown("No supported capabilities are reported in the catalog; absence is not proof of incompatibility."),
    access: accessFact(row),
    catalogState: states[model.state] ? known(states[model.state], model.state_reason || "Catalog state is not a live health check.")
      : unknown("Route state is not reported in the catalog."),
    health: unknown("Observed route health is not included in the catalog. Open model details for live health."),
  };
}
