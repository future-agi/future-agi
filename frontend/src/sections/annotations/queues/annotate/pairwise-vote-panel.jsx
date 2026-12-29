import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import CellMarkdown from "src/sections/common/CellMarkdown";

const CHOICES = [
  { value: "A", label: "A is better" },
  { value: "B", label: "B is better" },
  { value: "tie", label: "Tie" },
];

// eslint-disable-next-line react-refresh/only-export-components
export const pairwiseChoiceLabel = (choice) =>
  CHOICES.find(({ value }) => value === choice)?.label || choice;

/** Takes one person's vote on the open pair. Mount it with the item's id as key. */
export default function PairwiseVotePanel({
  vote,
  instructions,
  reviewFeedback,
  onSubmit,
  onDirtyChange,
  isPending,
  readOnly,
  readOnlyReason,
}) {
  const savedComment = vote?.comment || "";
  const [comment, setComment] = useState(savedComment);

  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);

  return (
    <Stack spacing={2} sx={{ p: 2, overflow: "auto", height: "100%" }}>
      <Typography variant="subtitle1">Compare A and B</Typography>
      {instructions && (
        <Box
          sx={{
            bgcolor: "background.neutral",
            borderRadius: "4px",
            p: 1.5,
            maxHeight: 280,
            overflow: "auto",
            flexShrink: 0,
          }}
        >
          <CellMarkdown text={instructions} fontSize={11} spacing={6} />
        </Box>
      )}
      {reviewFeedback && (
        <Alert severity="warning">
          <Typography variant="subtitle2">Changes requested</Typography>
          <Typography variant="body2" sx={{ whiteSpace: "pre-wrap" }}>
            {reviewFeedback}
          </Typography>
        </Alert>
      )}
      {vote?.choice && (
        <Typography variant="body2" color="text.secondary">
          Your saved vote: {pairwiseChoiceLabel(vote.choice)}
        </Typography>
      )}
      {readOnlyReason && <Alert severity="info">{readOnlyReason}</Alert>}
      <TextField
        label="Comment"
        multiline
        minRows={3}
        value={comment}
        disabled={readOnly || isPending}
        inputProps={{ maxLength: 10000 }}
        onChange={(event) => {
          setComment(event.target.value);
          onDirtyChange?.(event.target.value !== savedComment);
        }}
        helperText="Optional. Write your reason before you vote."
      />
      {/* onClick, not the group's onChange: choosing the saved result again
          saves a changed comment. */}
      <ToggleButtonGroup
        exclusive
        fullWidth
        size="small"
        value={vote?.choice ?? null}
        disabled={readOnly || isPending}
        aria-label="Your vote"
      >
        {CHOICES.map(({ value, label }) => (
          <ToggleButton
            key={value}
            value={value}
            onClick={() => onSubmit({ choice: value, comment })}
          >
            {label}
          </ToggleButton>
        ))}
      </ToggleButtonGroup>
      {!readOnly && (
        <Typography variant="caption" color="text.secondary">
          Your vote is saved at once and the next pair opens.
        </Typography>
      )}
    </Stack>
  );
}

PairwiseVotePanel.propTypes = {
  vote: PropTypes.object,
  instructions: PropTypes.string,
  reviewFeedback: PropTypes.string,
  onSubmit: PropTypes.func.isRequired,
  onDirtyChange: PropTypes.func,
  isPending: PropTypes.bool,
  readOnly: PropTypes.bool,
  readOnlyReason: PropTypes.string,
};
