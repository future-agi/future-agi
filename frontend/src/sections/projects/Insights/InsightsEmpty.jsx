import React from "react";
import PropTypes from "prop-types";
import { Button } from "@mui/material";
import EmptyState from "src/components/empty-state";

const DESCRIPTION =
  "A report reads your traffic, groups it into categories and cites the conversations behind every number.";

/**
 * The right pane before the first report. New report opens the creation
 * flow, where the lens is picked; the rail lists the templates too.
 * `description` names what a report reads where it isn't Observe's traffic.
 */
export default function InsightsEmpty({ onNew, description = DESCRIPTION }) {
  return (
    <EmptyState
      icon="solar:chart-square-linear"
      title="No reports yet"
      description={description}
      action={
        <Button
          variant="contained"
          color="primary"
          size="small"
          onClick={() => onNew()}
        >
          New report
        </Button>
      }
    />
  );
}

InsightsEmpty.propTypes = {
  onNew: PropTypes.func.isRequired,
  description: PropTypes.string,
};
