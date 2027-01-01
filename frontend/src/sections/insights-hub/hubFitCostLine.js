import { unitWords } from "src/sections/topics/explore/api/configApi";
import { creditsAsUsd } from "src/sections/topics/explore/live/creditUnit";
import { HUB_TAB_LABELS, HUB_TABS } from "./insightsHubLinks";

// The words of How they fit together's cost line (HubFitCost.jsx): what each
// of the project's tabs costs for 1,000 of its units, from the project's
// prices (E38) and its Topics settings.

// "$0", "<$0.01", "~$0.02", "~$1.00", "~$10.00": server cents shown in USD.
function perThousandText(value) {
  if (value === 0) return "$0";
  const text = creditsAsUsd(value);
  return text.startsWith("<") ? text : `~${text}`;
}

/**
 * The tabs' prices in `tabs` order, each `{ tab, value }`, from the E38
 * result and the project's Topics settings; null where nothing is billed or
 * no tab has a price.
 */
export function tabPrices(pricing, config, tabs) {
  if (!pricing?.billed) return null;
  const perK = pricing.per_1k || {};
  // Topics reads with a model unless it last read without one (Basic).
  const basic = config?.reading_mode === "basic";
  const model = config?.reading_model || "fast";
  const priceOf = {
    [HUB_TABS.TOPICS]: basic ? 0 : perK.topics?.[model],
    [HUB_TABS.ASK]: perK.ask,
    [HUB_TABS.REPORTS]: perK.reports,
  };
  const prices = tabs
    .map((tab) => ({ tab, value: priceOf[tab] }))
    .filter(({ value }) => Number.isFinite(value) && value >= 0);
  return prices.length ? prices : null;
}

/**
 * "Est. cost per 1,000 sessions: Topics ~$0.02 · Ask ~$0.59 · Insights ~$10.00",
 * or null when there is nothing to say.
 */
export function costLine(pricing, config, tabs) {
  const prices = tabPrices(pricing, config, tabs);
  if (!prices) return null;
  const text = prices
    .map(({ tab, value }) => `${HUB_TAB_LABELS[tab]} ${perThousandText(value)}`)
    .join(" · ");
  return `Est. cost per 1,000 ${unitWords(config).many}: ${text}`;
}
