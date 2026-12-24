import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";

// A prompt version's or a model's name in a proof's header, written whole.
// It wraps rather than being cut short, so two names that share a long start
// read apart for everyone, by eye, by keyboard or by screen reader, with
// nothing to hover. A line breaks after a provider's "/" or at a hyphen
// before it breaks inside a word ("anthropic/" then "claude-haiku-5-5", not
// "anthropic/cla" then "ude-haiku-5-"). The column is held as wide as the
// longest part, up to MAX_PART_CH, so a model's own name stays on one line
// ("claude-haiku-5-5", not "claude-haiku-" then "5-5").
const MAX_PART_CH = 22;

export default function ProofName({ name }) {
  const parts = String(name ?? "").split("/");
  const longest = Math.max(0, ...parts.map((part) => part.length));
  return (
    <Box
      component="span"
      data-testid="why-proof-name"
      sx={{
        display: "block",
        minWidth: `${Math.min(longest, MAX_PART_CH)}ch`,
        whiteSpace: "normal",
        overflowWrap: "break-word",
      }}
    >
      {parts.map((part, i) => (
        <React.Fragment key={i}>
          {i > 0 && (
            <>
              /<wbr />
            </>
          )}
          {part}
        </React.Fragment>
      ))}
    </Box>
  );
}

ProofName.propTypes = { name: PropTypes.string.isRequired };
