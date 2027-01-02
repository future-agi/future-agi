import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";

import {
  callRowOutcome,
  formatBackgroundNoise,
  isCallNotStarted,
} from "./trace/traceTable.constants";

// How a result sent from outside came by its persona, by `persona_attribution`.
const ATTRIBUTION_TAGS = {
  mapped: "Mapped",
  unknown: "Unknown persona",
  // The result named only its scenario: the persona is the row's it was created for.
  scenario_row: "From the scenario row",
};

/**
 * The drawer header's one-line summary of the open call: its outcome, then
 * which scenario and persona it ran, so stepping between rows shows where you
 * landed.
 */
export default function CallHeadline({ task }) {
  const outcome = callRowOutcome(task);
  const attributionTag = ATTRIBUTION_TAGS[task.personaAttribution] ?? null;
  const personaLabel =
    task.persona && attributionTag && task.persona !== attributionTag
      ? `${task.persona} (${attributionTag})`
      : task.persona ||
        (attributionTag === ATTRIBUTION_TAGS.scenario_row
          ? null
          : attributionTag);
  const noise = formatBackgroundNoise(task);
  const rest = [
    isCallNotStarted(task) && "Not charged",
    task.sourceScenario,
    personaLabel,
    noise?.headline,
  ].filter(Boolean);
  const full = [outcome.label, ...rest].join(" · ");
  return (
    <Typography
      noWrap
      title={full}
      sx={{ typography: "s2", minWidth: 0, flexShrink: 1 }}
    >
      <Box
        component="span"
        sx={{ color: outcome.color, fontWeight: "fontWeightMedium" }}
      >
        {outcome.label}
      </Box>
      {rest.length > 0 && (
        <Box component="span" sx={{ color: "text.secondary" }}>
          {` · ${rest.join(" · ")}`}
        </Box>
      )}
    </Typography>
  );
}
CallHeadline.propTypes = {
  task: PropTypes.shape({
    status: PropTypes.string,
    failureCode: PropTypes.string,
    sourceScenario: PropTypes.string,
    persona: PropTypes.string,
    personaAttribution: PropTypes.string,
    backgroundNoise: PropTypes.string,
    backgroundNoiseLabel: PropTypes.string,
    backgroundNoiseOn: PropTypes.bool,
  }).isRequired,
};
