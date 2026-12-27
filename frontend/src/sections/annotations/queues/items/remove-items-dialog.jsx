import React from "react";
import PropTypes from "prop-types";
import {
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
} from "@mui/material";
import { useQueueRemovalCounts } from "src/api/annotation-queues/annotation-queues";

const answersOf = (count) => `${count} answer${count === 1 ? "" : "s"}`;

// What a removal does to the answers on the items, in one line.
function answersText({ counts, isError, items }) {
  if (isError) {
    return `The answers could not be counted. Answers given in this queue are deleted with the ${items}.`;
  }
  if (!counts) return "Counting the answers...";
  const { answers_removed: removed = 0, answers_kept: kept = 0 } = counts;
  if (removed > 0) {
    return `${answersOf(removed)} given in this queue ${removed === 1 ? "is" : "are"} deleted with the ${items}.`;
  }
  if (kept > 0) {
    return `No answers are deleted. ${answersOf(kept)} ${kept === 1 ? "stays" : "stay"} on what was answered.`;
  }
  return "No answers are deleted.";
}

/** Asks before items leave a queue, and says how many answers go with them. */
export default function RemoveItemsDialog({
  open,
  queueId,
  itemIds,
  onClose,
  onConfirm,
}) {
  const { data, isError, isFetching } = useQueueRemovalCounts(
    queueId,
    itemIds,
    { enabled: open },
  );
  const counts = isFetching ? null : data;
  const one = itemIds.length === 1;
  return (
    <Dialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 560 } }}
      fullWidth
    >
      <DialogTitle>
        {one ? "Remove Item" : `Remove ${itemIds.length} Items`}
      </DialogTitle>
      <DialogContent>
        <DialogContentText>
          {`Remove ${one ? "this item" : "these items"} from the queue? This action cannot be undone.`}
        </DialogContentText>
        <DialogContentText role="status" sx={{ mt: 1 }}>
          {answersText({
            counts,
            isError: isError && !isFetching,
            items: one ? "item" : "items",
          })}
        </DialogContentText>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        {/* Nobody removes before it is said what goes with the items. */}
        <Button
          onClick={onConfirm}
          color="error"
          variant="contained"
          disabled={isFetching}
        >
          Remove
        </Button>
      </DialogActions>
    </Dialog>
  );
}

RemoveItemsDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  queueId: PropTypes.string,
  itemIds: PropTypes.arrayOf(PropTypes.string).isRequired,
  onClose: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
};
