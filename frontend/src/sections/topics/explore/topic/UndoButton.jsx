import React, { useState } from "react";
import PropTypes from "prop-types";
import { Button } from "@mui/material";

// Says that the undo is on its way until the server answers, and is pressed
// once.
export default function UndoButton({ onUndo }) {
  const [busy, setBusy] = useState(false);
  const undo = async () => {
    setBusy(true);
    await onUndo();
    setBusy(false);
  };
  return (
    <Button color="inherit" size="small" disabled={busy} onClick={undo}>
      {busy ? "Undoing…" : "Undo"}
    </Button>
  );
}
UndoButton.propTypes = { onUndo: PropTypes.func.isRequired };
