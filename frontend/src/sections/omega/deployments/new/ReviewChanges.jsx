import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

// How the review of a redeploy says what happens to each setting
// (`redeployChanges` in lib/redeploy.js). A new deployment has no `changes`.

const mono = { fontFamily: "monospace", fontSize: 12 };

const KINDS = [
  ["added", "New"],
  ["changed", "Changed"],
  ["kept", "Kept"],
  ["removed", "Removed"],
];

/** The names of one setting: a plain list, or what a redeploy does to each. */
export function ReviewNames({ names, changes, words = {} }) {
  if (!changes)
    return names.length ? (
      <Box component="span" sx={mono}>
        {names.join(", ")}
      </Box>
    ) : (
      "None"
    );
  const lines = KINDS.filter(([kind]) => changes[kind].length > 0);
  if (lines.length === 0) return "None";
  return lines.map(([kind, word]) => (
    <Box key={kind} data-testid={`review-${kind}`}>
      {words[kind] || word}:{" "}
      <Box component="span" sx={mono}>
        {changes[kind].join(", ")}
      </Box>
    </Box>
  ));
}

ReviewNames.propTypes = {
  names: PropTypes.arrayOf(PropTypes.string).isRequired,
  changes: PropTypes.object,
  words: PropTypes.object,
};

/** After a setting's own words: whether the redeploy changes it, and from what. */
export function ReviewChange({ change, before }) {
  if (!change) return null;
  const was = before ? `, was ${before}` : "";
  return (
    <Typography component="span" typography="s2" color="text.secondary">
      {change.changed ? ` · changed${was}` : " · stays as it is"}
    </Typography>
  );
}

ReviewChange.propTypes = {
  change: PropTypes.object,
  before: PropTypes.string,
};
