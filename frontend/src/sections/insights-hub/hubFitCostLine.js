import { unitWords } from "src/sections/topics/explore/api/configApi";
import { HUB_TABS } from "./insightsHubLinks";

// The words of How they fit together's cost line (HubFitCost.jsx): what each
// of the project's tabs costs for 1,000 of its units, from the project's
// prices (E38) and its Topics settings.

const LABEL = {
  [HUB_TABS.TOPICS]: "Topics",
  [HUB_TABS.ASK]: "Ask",
  [HUB_TABS.REPORTS]: "Reports",
};

// "~2", "~1.5", "~1,000": whole credits from 10 up, one decimal below.
function perThousandText(value) {
  if (value === 0) return "0";
  const rounded = value < 10 ? Math.round(value * 10) / 10 : Math.round(value);
  return `~${rounded.toLocaleString("en-US")}`;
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
 * "Credits per 1,000 sessions: Topics ~2 · Ask ~59 · Reports ~1,000", or
 * null when there is nothing to say.
 */
export function costLine(pricing, config, tabs) {
  const prices = tabPrices(pricing, config, tabs);
  if (!prices) return null;
  const text = prices
    .map(({ tab, value }) => `${LABEL[tab]} ${perThousandText(value)}`)
    .join(" · ");
  return `Credits per 1,000 ${unitWords(config).many}: ${text}`;
}
