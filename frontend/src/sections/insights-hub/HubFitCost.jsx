import React from "react";
import PropTypes from "prop-types";
import { Typography } from "@mui/material";
import { useTopicsConfig } from "src/sections/topics/explore/api/configApi";
import { useLiveRead } from "src/sections/topics/explore/live/liveApi";
import { costLine } from "./hubFitCostLine";
import { HUB_TABS } from "./insightsHubLinks";

// "Est. cost per 1,000 sessions: Topics ~$0.02 · Ask ~$0.59 · Insights ~$10.00",
// under the hand-offs in "How they fit together": what each of the project's
// tabs costs for the same number of units, from the project's prices (E38). Topics
// is priced at the model it reads with (Fast unless its settings say
// otherwise); reading in Basic mode uses no model and costs nothing. A price
// the server does not give is left out, and nothing shows where nothing is
// billed (self-hosted), or while the prices load or fail.

const QUIET = { upgradeRefusalHandled: true };

export default function HubFitCost({ projectId, tabs }) {
  const pricing = useLiveRead(
    "pricing",
    { project_id: projectId },
    true,
    QUIET,
  );
  const configQuery = useTopicsConfig(projectId, QUIET);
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
