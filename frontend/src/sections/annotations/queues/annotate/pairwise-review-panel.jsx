import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { Alert, Button, Stack, TextField, Typography } from "@mui/material";
import { pairwiseChoiceLabel } from "./pairwise-vote-panel";

/** The votes on the open pair, and the decision of a reviewer on them. */
export default function PairwiseReviewPanel({
  votes,
  reviewNotes,
  showReviewActions,
  isPending,
  onApprove,
  onReject,
  onDirtyChange,
}) {
  const [notes, setNotes] = useState("");
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);

  return (
    <Stack spacing={2} sx={{ p: 2, overflow: "auto", height: "100%" }}>
      <Typography variant="subtitle1">Votes on this pair</Typography>
      {!votes.length && (
        <Alert severity="info">Nobody has voted on this pair yet.</Alert>
      )}
      {votes.map((vote) => (
        <Stack key={vote.id} spacing={0.5} data-testid="pairwise-vote">
          <Typography variant="subtitle2">
            {vote.annotator_name || vote.annotator_email || "Former member"}
          </Typography>
          <Typography variant="body2">
            {pairwiseChoiceLabel(vote.choice)}
          </Typography>
          {vote.comment && (
            <Typography
              variant="body2"
              color="text.secondary"
              sx={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}
            >
              {vote.comment}
            </Typography>
          )}
        </Stack>
      ))}
      {reviewNotes && (
        <Alert severity="info">Review notes: {reviewNotes}</Alert>
      )}
      {showReviewActions && (
        <>
          <TextField
            label="Review feedback"
            multiline
            minRows={3}
            value={notes}
            disabled={isPending}
            helperText="Required when requesting changes."
            onChange={(event) => {
              setNotes(event.target.value);
              onDirtyChange?.(Boolean(event.target.value));
            }}
          />
          <Stack direction="row" spacing={1}>
            <Button
              variant="contained"
              color="primary"
              disabled={isPending}
              onClick={() => onApprove({ notes: notes.trim() })}
            >
              Approve
            </Button>
            <Button
              variant="outlined"
              color="primary"
              disabled={isPending || !notes.trim()}
              onClick={() => onReject({ notes: notes.trim() })}
            >
              Request changes
            </Button>
          </Stack>
        </>
      )}
    </Stack>
  );
}

PairwiseReviewPanel.propTypes = {
  votes: PropTypes.array.isRequired,
  reviewNotes: PropTypes.string,
  showReviewActions: PropTypes.bool,
  isPending: PropTypes.bool,
  onApprove: PropTypes.func.isRequired,
  onReject: PropTypes.func.isRequired,
  onDirtyChange: PropTypes.func,
};
