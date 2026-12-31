import PropTypes from "prop-types";
import { useState } from "react";
import {
  Alert,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { pairSourceLabel, useAddPair } from "./pair-sources";

/** Shows which of two selected sources is A and which is B, and adds them. */
export default function ConfirmPairDialog({
  queueId,
  queueName,
  sources,
  onAdded,
  onClose,
}) {
  const [swapped, setSwapped] = useState(false);
  const [sourceA, sourceB] = swapped ? [sources[1], sources[0]] : sources;
  const { addPair, isPending, error, clearError } = useAddPair({
    queueId,
    onAdded,
  });

  return (
    <ClosableDialog
      open
      onClose={isPending ? undefined : onClose}
      fullWidth
      maxWidth="xs"
      aria-labelledby="confirm-pair-title"
    >
      <DialogTitle id="confirm-pair-title">
        {queueName ? `Add pair to ${queueName}` : "Add pair"}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={1.5}>
          <Typography variant="body2" color="text.secondary">
            Annotators compare these two sources and vote A, B or tie.
          </Typography>
          {error && <Alert severity="error">{error}</Alert>}
          {[
            ["A", sourceA],
            ["B", sourceB],
          ].map(([letter, source]) => (
            <Typography
              key={letter}
              variant="body2"
              data-testid={`pair-source-${letter}`}
              title={source.source_id}
            >
              <strong>{letter}</strong> {pairSourceLabel(source)}
            </Typography>
          ))}
          <Button
            size="small"
            variant="outlined"
            disabled={isPending}
            startIcon={<Iconify icon="solar:transfer-horizontal-linear" />}
            onClick={() => {
              clearError();
              setSwapped((value) => !value);
            }}
            sx={{ alignSelf: "flex-start" }}
          >
            Swap A and B
          </Button>
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={isPending}>
          Cancel
        </Button>
        <Button
          variant="contained"
          disabled={isPending}
          onClick={() => addPair(sourceA, sourceB)}
        >
          {isPending ? "Adding pair…" : "Add pair"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

ConfirmPairDialog.propTypes = {
  queueId: PropTypes.string.isRequired,
  queueName: PropTypes.string,
  sources: PropTypes.arrayOf(PropTypes.object).isRequired,
  onAdded: PropTypes.func,
  onClose: PropTypes.func.isRequired,
};
