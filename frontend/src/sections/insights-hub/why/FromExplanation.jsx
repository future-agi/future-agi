import React from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { Alert, Button } from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";

// The line above Ask's composer and the new report form when they were
// opened from a change explanation: what they came from, and Back to it.
// Back goes to the seed's own `back` link when it has one, else to the
// explanation the seed names, else one step back in the browser's history.

function explanationBackLink(seed, projectId) {
  const href = seed?.back?.href;
  if (
    typeof href === "string" &&
    href.startsWith("/") &&
    !href.startsWith("//")
  ) {
    return href;
  }
  const id = seed?.explanationId;
  if (!id || !projectId) return null;
  return paths.dashboard.insightsHub.why(projectId, id);
}

export default function FromExplanation({ seed, projectId, text }) {
  const navigate = useNavigate();
  const back = explanationBackLink(seed, projectId);
  return (
    <Alert
      severity="info"
      icon={<Iconify icon="solar:question-circle-linear" width={20} />}
      data-testid="from-explanation"
      action={
        <Button
          size="small"
          color="inherit"
          onClick={() => (back ? navigate(back) : navigate(-1))}
        >
          Back
        </Button>
      }
    >
      {text}
    </Alert>
  );
}

FromExplanation.propTypes = {
  /** The hand-off seed: `{ title, explanationId, back? }`. */
  seed: PropTypes.object,
  projectId: PropTypes.string,
  text: PropTypes.string.isRequired,
};
