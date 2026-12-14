import PropTypes from "prop-types";
import { Button } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import { REVIEW_COPY } from "./designReview.constants";

export default function RemoveImpactDialog({
  pending,
  busy,
  onClose,
  onConfirm,
}) {
  return (
    <ConfirmDialog
      open={Boolean(pending)}
      onClose={onClose}
      title={pending ? REVIEW_COPY.removeTitle(pending.name) : ""}
      content={pending ? REVIEW_COPY.removeContent(pending.impact) : ""}
      action={
        <Button
          variant="contained"
          color="error"
          disabled={busy}
          onClick={() => onConfirm(pending)}
        >
          {REVIEW_COPY.removeAnyway}
        </Button>
      }
    />
  );
}

RemoveImpactDialog.propTypes = {
  pending: PropTypes.shape({
    name: PropTypes.string.isRequired,
    impact: PropTypes.shape({
      tools: PropTypes.array.isRequired,
      rules: PropTypes.array.isRequired,
    }).isRequired,
  }),
  busy: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
};
