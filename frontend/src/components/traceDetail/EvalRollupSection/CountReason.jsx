import React from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";

import OverflowTooltip from "src/components/tooltip/OverflowTooltip";

import { countReason } from "./utils";

// A name inside the sentence: whole on one line (never split at its hyphens),
// at most the card's width, ending in an ellipsis with the full name on hover.
// The quotes sit inside it so the name alone stays the card title's text.
const Name = ({ children }) => (
  <OverflowTooltip title={children}>
    <Box
      component="span"
      data-name=""
      sx={{
        display: "inline-block",
        maxWidth: "100%",
        verticalAlign: "bottom",
        whiteSpace: "nowrap",
        overflow: "hidden",
        textOverflow: "ellipsis",
        color: "text.primary",
      }}
    >
      {`“${children}”`}
    </Box>
  </OverflowTooltip>
);

Name.propTypes = { children: PropTypes.string.isRequired };

const joinNames = (names, more) => {
  const parts = names.map((name, index) => (
    <Name key={`${name}-${index}`}>{name}</Name>
  ));
  const out = [];
  parts.forEach((part, index) => {
    if (index > 0) {
      const last = index === parts.length - 1 && !more;
      out.push(last ? " and " : ", ");
    }
    out.push(part);
  });
  if (more) out.push(` and ${more} more`);
  return out;
};

// Says why the card's count is what it is, from the same data: "0 of 1
// evaluated span passed: “judge” failed on “child”."
const CountReason = ({ evalRow }) => {
  const reason = countReason(evalRow);
  if (!reason) return null;
  const { passed, total, failedOn, moreFailed } = reason;
  const spans = total === 1 ? "span" : "spans";
  const failed = failedOn.length > 0;
  return (
    <Typography
      data-testid="eval-count-reason"
      variant="body2"
      color="text.secondary"
      sx={{ pb: 0.5 }}
    >
      {`${passed} of ${total} evaluated ${spans} passed${failed ? ": " : "."}`}
      {failed && (
        <>
          {evalRow.eval_name ? <Name>{evalRow.eval_name}</Name> : "It"}
          {" failed on "}
          {joinNames(failedOn, moreFailed)}
          {"."}
        </>
      )}
    </Typography>
  );
};

CountReason.propTypes = { evalRow: PropTypes.object.isRequired };

export default CountReason;
