import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";

// A prompt version's or a model's name in a proof's header, written whole.
// It wraps rather than being cut short, so two names that share a long start
// read apart for everyone, by eye, by keyboard or by screen reader, with
// nothing to hover.
export default function ProofName({ name }) {
  return (
    <Box
      component="span"
      data-testid="why-proof-name"
      sx={{
        display: "block",
        minWidth: 0,
        whiteSpace: "normal",
        overflowWrap: "anywhere",
      }}
    >
      {name}
    </Box>
  );
}

ProofName.propTypes = { name: PropTypes.string.isRequired };
