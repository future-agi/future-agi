import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";

// Saved checks with a mistake in a rule or a pattern. Each note says what is
// wrong and what the check does all the same: nothing, only a part, or
// everything. It is the server that knows.
export default function GuardrailNotes({ notes = [] }) {
  if (!notes.length) return null;
  return (
    <Alert severity="warning" data-testid="guardrail-notes">
      <AlertTitle>A mistake in a saved check</AlertTitle>
      <Box component="ul" sx={{ m: 0, pl: 2.5 }}>
        {notes.map((note) => (
          <Box component="li" key={note} sx={{ overflowWrap: "anywhere" }}>
            {note}
          </Box>
        ))}
      </Box>
    </Alert>
  );
}

GuardrailNotes.propTypes = {
  notes: PropTypes.arrayOf(PropTypes.string),
};
