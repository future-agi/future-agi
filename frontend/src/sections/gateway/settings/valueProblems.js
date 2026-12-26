import { extractChannels } from "../monitoring/alertingModel";
import { isMaskedSecret } from "../components/SecretField";

// Values of the organization config that can only be a mistake, with a sentence
// for the person. The server refuses the same ones (services/config_values.py).
// A value that is saved already is left alone: it must not hold up another change.

export const CHECK_TIMEOUT_HINT = "Use 100 to 60000";
const NAME_USED = "This name is used by another channel.";

/** A time limit for checks that the Rules tab of Guardrails would refuse too. */
export function badCheckTimeout(guardrails, saved) {
  const read = (section) => section?.timeout_ms ?? section?.timeoutMs ?? "";
  const value = read(guardrails);
  if (value === "" || value === read(saved)) return false;
  const ms = Number(value);
  return !Number.isInteger(ms) || ms < 100 || ms > 60000;
}

const channelsOf = (alerting) => extractChannels({ alerting }).filter(Boolean);
const named = (channels, name) => channels.filter((ch) => ch.name === name);

/** Why a channel cannot be added under `name`; null if it can. */
export const channelNameProblem = (alerting, name) =>
  named(channelsOf(alerting), name.trim()).length > 0 ? NAME_USED : null;

function alertingProblem(alerting, saved) {
  if (!alerting?.enabled) return null;
  const channels = channelsOf(alerting);
  const before = channelsOf(saved);
  for (const { name, type, url } of channels) {
    // A blank after Replace keeps the stored address (SecretField).
    const kept = named(before, name).some(
      (old) => isMaskedSecret(old.url) || (old.type === type && !old.url),
    );
    if ((type === "webhook" || type === "slack") && !url && !kept)
      return `Give the alert channel "${name}" in Alerting a URL, or remove it.`;
  }
  const twice = channels.find(
    ({ name }) =>
      named(channels, name).length > Math.max(1, named(before, name).length),
  );
  return twice
    ? `Two alert channels in Alerting have the name "${twice.name}", and only one would get alerts. Remove one.`
    : null;
}

export const belowZero = (price) => Number(price) < 0;

function priceProblem(entries, saved, prices, place) {
  for (const [model, entry] of Object.entries(entries || {})) {
    const before = prices(saved?.[model]) || {};
    const bad = Object.entries(prices(entry) || {}).some(
      ([field, price]) => belowZero(price) && price !== before[field],
    );
    if (bad) return `A price of "${model}" in ${place} is below zero.`;
  }
  return null;
}

/** What a changed value of the draft does wrong; null if nothing. */
export function valueProblem(draft, saved) {
  const custom = (costs) => costs?.custom_pricing || costs?.customPricing;
  return (
    (badCheckTimeout(draft.guardrails, saved.guardrails)
      ? "Give the timeout of the checks in Guardrails 100 to 60000 ms, or clear it."
      : null) ??
    alertingProblem(draft.alerting, saved.alerting) ??
    priceProblem(
      draft.model_database?.overrides,
      saved.model_database?.overrides,
      (override) => override?.pricing,
      "Model database",
    ) ??
    priceProblem(
      custom(draft.cost_tracking),
      custom(saved.cost_tracking),
      (prices) => prices,
      "Budgets > Custom pricing",
    )
  );
}
