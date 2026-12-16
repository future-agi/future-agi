import React from "react";
import PropTypes from "prop-types";
import { Typography } from "@mui/material";
import {
  unitWords,
  useTopicsConfig,
} from "src/sections/topics/explore/api/configApi";
import { useLiveRead } from "src/sections/topics/explore/live/liveApi";
import { HUB_TABS } from "./insightsHubLinks";

// "Credits per 1,000 sessions: Topics ~2 · Ask ~59 · Reports ~1,000", under
// the hand-offs in "How they fit together": what each of the project's tabs
// costs for the same number of units, from the project's prices (E38). Topics
// is priced at the model it reads with (Fast unless its settings say
// otherwise); reading in Basic mode uses no model and costs nothing. A price
// the server does not give is left out, and nothing shows where nothing is
// billed (self-hosted), or while the prices load or fail.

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

/** The line's text, or null when there is nothing to say. */
export function costLine(pricing, config, tabs) {
  const prices = tabPrices(pricing, config, tabs);
  if (!prices) return null;
  const text = prices
    .map(({ tab, value }) => `${LABEL[tab]} ${perThousandText(value)}`)
    .join(" · ");
  return `Credits per 1,000 ${unitWords(config).many}: ${text}`;
}

export default function HubFitCost({ projectId, tabs }) {
  const pricing = useLiveRead("pricing", { project_id: projectId });
  const configQuery = useTopicsConfig(projectId);
  // Topics' price needs its reading model, so wait for the settings read.
  if (configQuery.isLoading) return null;
  const line = costLine(pricing.data, configQuery.data, tabs);
  if (!line) return null;
  return (
    <Typography
      variant="s3"
      component="p"
      sx={{
        m: 0,
        mt: 1.5,
        pt: 1,
        px: 1,
        borderTop: "1px solid",
        borderColor: "divider",
        color: "text.tertiary",
        fontVariantNumeric: "tabular-nums",
      }}
    >
      {line}
    </Typography>
  );
}

HubFitCost.propTypes = {
  projectId: PropTypes.string.isRequired,
  tabs: PropTypes.arrayOf(PropTypes.oneOf(Object.values(HUB_TABS))).isRequired,
};
