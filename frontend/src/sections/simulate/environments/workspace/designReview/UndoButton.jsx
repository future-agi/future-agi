import PropTypes from "prop-types";
import { Button } from "@mui/material";
import { REVIEW_COPY, undoActionSx } from "./designReview.constants";

// Sits on a removed item's own row, so it undoes that item and no other.
export default function UndoButton({ label, busy = false, onClick }) {
  return (
    <Button
      size="small"
      variant="outlined"
      disabled={busy}
      onClick={onClick}
      aria-label={REVIEW_COPY.undoNamed(label)}
      sx={undoActionSx}
    >
      {REVIEW_COPY.undo}
    </Button>
  );
}

UndoButton.propTypes = {
  label: PropTypes.string.isRequired,
  busy: PropTypes.bool,
  onClick: PropTypes.func.isRequired,
};
