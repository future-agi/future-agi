import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Link, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { useWhyInHub } from "./whyList";

// A small inline "Why?" link a screen puts beside a number that moved. It
// shows only where there is something to open: a saved explanation, or a
// change that fits the move by timing (which opens the list of changes).
// The page it opens reads `location.state`: `from` names the screen to go
// back to, and `filters` are the filters that were on there.
//
// An explanation is worked out on all sessions, so with filters on the
// tooltip says the filter is not applied there.

export const WHY_LINK_LABEL = "Why?";

const hasFilters = (filters) => Array.isArray(filters) && filters.length > 0;

/** The tooltip: the caller's own, then the unfiltered note when filtered. */
export function whyLinkTip({ tip, filters, filterText } = {}) {
  const own = typeof tip === "string" ? tip.trim() : "";
  if (!hasFilters(filters)) return own;
  const which =
    typeof filterText === "string" && filterText.trim()
      ? ` (${filterText.trim()})`
      : "";
  const note = `Uses all sessions. Your filter${which} is not applied.`;
  if (!own) return note;
  return /[.?!]$/.test(own) ? `${own} ${note}` : `${own}. ${note}`;
}

export default function WhyLink({
  explanationId,
  fit = false,
  from,
  filters,
  filterText,
  tip,
  label = WHY_LINK_LABEL,
  small = false,
  projectId: ownProject,
}) {
  const { on, projectId: hubProject } = useWhyInHub();
  const projectId = ownProject || hubProject;
  const id =
    explanationId === undefined || explanationId === null
      ? ""
      : String(explanationId);
  if (!on || !projectId || (!id && !fit)) return null;
  const to = id
    ? paths.dashboard.insightsHub.why(projectId, id)
    : paths.dashboard.insightsHub.whyList(projectId);
  const state = hasFilters(filters) ? { from, filters } : { from };
  const title = whyLinkTip({ tip, filters, filterText });
  const link = (
    <Link
      component={RouterLink}
      to={to}
      state={state}
      variant={small ? "s3" : "s1"}
      underline="hover"
      data-testid="why-link"
      // Inside a clickable row or card, the link alone handles a click or
      // Enter.
      onClick={(event) => event.stopPropagation()}
      onKeyDown={(event) => {
        if (event.key === "Enter") event.stopPropagation();
      }}
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 0.5,
        whiteSpace: "nowrap",
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "border.focus",
          outlineOffset: 2,
        },
      }}
    >
      <Iconify icon="solar:question-circle-linear" width={small ? 12 : 14} />
      {label}
    </Link>
  );
  // describeChild keeps the label as the text the link is named by.
  return title ? (
    <Tooltip title={title} describeChild>
      {link}
    </Tooltip>
  ) : (
    link
  );
}

WhyLink.propTypes = {
  // A saved explanation to open.
  explanationId: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  // Without one: a change fits the move by timing; opens the list.
  fit: PropTypes.bool,
  // The screen to go back to: "topics", "ask" or "list".
  from: PropTypes.string.isRequired,
  // The filters on where the link sits, if any.
  filters: PropTypes.array,
  // The filters in words ("Language is Spanish"), for the tooltip.
  filterText: PropTypes.string,
  tip: PropTypes.string,
  label: PropTypes.node,
  small: PropTypes.bool,
  // Defaults to the hub's project.
  projectId: PropTypes.string,
};
