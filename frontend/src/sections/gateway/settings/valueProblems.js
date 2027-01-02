import { routingValueProblems } from "./routingValueProblems";
import {
  invalidAlertHttpsUrl,
  requiresAlertHttps,
} from "../constants/alerting";
import { extractChannels, isOn } from "../monitoring/alertingModel";

// Values of the organization config that cannot be right, with a sentence for the
// person. The server refuses the same ones (services/config_values.py): only what
// the gateway reads, so nothing of a part that is off, and only what a save brings
// in. A value that is saved already does not hold up another change.

export const CHECK_TIMEOUT_HINT =
  "Enter a whole number from 100 to 60000 ms, or clear for the default.";
export const WHOLE_NUMBER_HINT = "Enter a whole number";
const NAME_USED = "This name is used by another channel.";

/** Check timeout bounds match the Rules editor and the API. */
export function badCheckTimeout(guardrails, saved) {
  const read = (section) => section?.timeout_ms ?? section?.timeoutMs ?? "";
  const value = read(guardrails);
  if (value === "" || value === read(saved)) return false;
  return (
    !Number.isInteger(Number(value)) ||
    Number(value) < 100 ||
    Number(value) > 60000
  );
}

/** A channel that is on and has nowhere to send an alert. */
export const lacksUrl = (channel) =>
  isOn(channel) &&
  ["webhook", "slack", "teams", "google_chat", "pagerduty"].includes(
    channel.type,
  ) &&
  !channel.url;

export const invalidSecureAlertUrl = (channel) =>
  isOn(channel) &&
  requiresAlertHttps(
    channel.type,
    channel.signing_secret ?? channel.signingSecret,
  ) &&
  invalidAlertHttpsUrl(channel.url);

const channelsOf = (alerting) => extractChannels({ alerting }).filter(Boolean);
const liveChannels = (alerting) =>
  alerting?.enabled ? channelsOf(alerting).filter(isOn) : [];

/** Why a channel cannot be added under `name`; null if it can. */
export const channelNameProblem = (alerting, name) =>
  channelsOf(alerting).some((ch) => ch.name === name.trim()) ? NAME_USED : null;

// An exact repeat of a channel changes nothing: the alert is sent once.
const differentOnes = (channels, name) =>
  new Set(
    channels
      .filter((ch) => ch.name === name)
      .map(({ type, url, headers }) => JSON.stringify([type, url, headers])),
  ).size;

function alertingProblem(alerting, saved) {
  if (alerting?.enabled !== false) {
    const entries = (section) =>
      Array.isArray(section?.rules)
        ? section.rules
        : Object.entries(section?.rules || {}).map(([name, rule]) => ({
            name,
            ...rule,
          }));
    const held = saved?.enabled === false ? [] : entries(saved);
    const bad = entries(alerting).find(
      (rule) =>
        rule.enabled !== false &&
        rule.threshold != null &&
        (!Number.isFinite(rule.threshold) || rule.threshold < 0) &&
        !held.some(
          (old) =>
            old.enabled !== false &&
            old.name === rule.name &&
            old.threshold === rule.threshold,
        ),
    );
    if (bad) return "Enter an alert threshold of 0 or more.";
  }
  const channels = liveChannels(alerting);
  const before = liveChannels(saved);
  const nowhere = channels.find(
    (ch) =>
      lacksUrl(ch) &&
      !before.some(
        (old) => old.name === ch.name && old.type === ch.type && !old.url,
      ),
  );
  if (nowhere)
    return `Give the alert channel "${nowhere.name}" in Alerting a URL, or remove it.`;
  const invalid = channels.find(
    (ch) =>
      invalidSecureAlertUrl(ch) &&
      !before.some(
        (old) =>
          old.name === ch.name &&
          old.type === ch.type &&
          old.url === ch.url &&
          invalidSecureAlertUrl(old),
      ),
  );
  if (invalid) return `Give the alert channel "${invalid.name}" an https URL.`;
  const missingKey = channels.find(
    (ch) =>
      ch.type === "pagerduty" &&
      !String(ch.routing_key ?? ch.routingKey ?? "").trim(),
  );
  if (missingKey)
    return `Give the PagerDuty channel "${missingKey.name}" a routing key.`;
  const twice = channels.find(
    ({ name }) =>
      differentOnes(channels, name) > Math.max(1, differentOnes(before, name)),
  );
  return twice
    ? `Two alert channels in Alerting have the name "${twice.name}", ` +
        "and only one would get alerts. Remove one."
    : null;
}

export const belowZero = (price) => Number(price) < 0;
/** What a price field says about its value; undefined if nothing. */
export const priceHint = (price) =>
  belowZero(price) ? "Below zero" : undefined;

// The gateway prices no call by a batch price.
const isBatchPrice = (field) => field.startsWith("batch");

function priceProblem(entries, saved, prices, place) {
  for (const [model, entry] of Object.entries(entries || {})) {
    const before = prices(saved?.[model]) || {};
    const bad = Object.entries(prices(entry) || {}).some(
      ([field, price]) =>
        !isBatchPrice(field) && belowZero(price) && price !== before[field],
    );
    if (bad) return `A price of "${model}" in ${place} is below zero.`;
  }
  return null;
}

/** What a changed value of the draft does wrong; null if nothing. */
export function valueProblem(draft, saved) {
  const custom = (costs) =>
    costs?.enabled ? costs.custom_pricing || costs.customPricing : undefined;
  return (
    (badCheckTimeout(draft.guardrails, saved.guardrails)
      ? CHECK_TIMEOUT_HINT
      : null) ??
    Object.values(routingValueProblems(draft.routing, saved.routing))[0] ??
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
