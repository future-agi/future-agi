import PropTypes from "prop-types";
import { useState } from "react";
import {
  Alert,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import {
  PAIR_SOURCE_OPTIONS,
  PROJECT_SOURCE_TYPES,
  isSamePairSource,
  toPairSource,
  useAddPair,
} from "./pair-sources";

/** Adds a pair by the ids of its two sources. */
export default function AddPairDialog({ queueId, queue, onAdded, onClose }) {
  const fixedSourceType = queue?.dataset
    ? "dataset_row"
    : queue?.agent_definition
      ? "call_execution"
      : null;
  const sourceOptions = queue?.project
    ? PAIR_SOURCE_OPTIONS.filter(({ value }) => PROJECT_SOURCE_TYPES.has(value))
    : PAIR_SOURCE_OPTIONS;
  const [sourceType, setSourceType] = useState(
    fixedSourceType || (queue?.project ? "trace" : "dataset_row"),
  );
  const [idA, setIdA] = useState("");
  const [idB, setIdB] = useState("");
  const [projectId, setProjectId] = useState(queue?.project || "");
  const { addPair, isPending, error } = useAddPair({
    queueId,
    onAdded: onAdded || onClose,
  });

  const source = (sourceId) =>
    toPairSource({ sourceType, sourceId, projectId: projectId.trim() });
  const bothGiven = Boolean(idA.trim() && idB.trim());
  const sameSource = bothGiven && isSamePairSource(source(idA), source(idB));

  const handleSubmit = (event) => {
    event.preventDefault();
    if (!bothGiven || sameSource || isPending) return;
    addPair(source(idA), source(idB));
  };

  return (
    <ClosableDialog
      open
      onClose={isPending ? undefined : onClose}
      fullWidth
      maxWidth="sm"
      aria-labelledby="add-pair-title"
    >
      <form onSubmit={handleSubmit}>
        <DialogTitle id="add-pair-title">Add pair by ID</DialogTitle>
        <DialogContent>
          <Stack spacing={2} sx={{ pt: 1 }}>
            <Typography variant="body2">
              Enter the IDs of two different sources to compare. Annotators see
              them as A and B, in this order.
            </Typography>
            {error && <Alert severity="error">{error}</Alert>}
            <TextField
              select
              label="Source type"
              value={sourceType}
              disabled={isPending || Boolean(fixedSourceType)}
              onChange={(event) => setSourceType(event.target.value)}
            >
              {sourceOptions.map(({ value, label }) => (
                <MenuItem key={value} value={value}>
                  {label}
                </MenuItem>
              ))}
            </TextField>
            {PROJECT_SOURCE_TYPES.has(sourceType) && (
              <TextField
                label="Project ID"
                value={projectId}
                disabled={isPending || Boolean(queue?.project)}
                onChange={(event) => setProjectId(event.target.value)}
                helperText="Optional. Needed only when an ID exists in more than one project."
              />
            )}
            <TextField
              label="Source A ID"
              value={idA}
              required
              disabled={isPending}
              inputProps={{ maxLength: 255 }}
              onChange={(event) => setIdA(event.target.value)}
            />
            <TextField
              label="Source B ID"
              value={idB}
              required
              disabled={isPending}
              inputProps={{ maxLength: 255 }}
              onChange={(event) => setIdB(event.target.value)}
              error={sameSource}
              helperText={
                sameSource
                  ? "Choose a different source for B."
                  : "Both sources must be in this workspace."
              }
            />
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={onClose} disabled={isPending}>
            Cancel
          </Button>
          <Button
            type="submit"
            variant="contained"
            disabled={!bothGiven || sameSource || isPending}
          >
            {isPending ? "Adding pair…" : "Add pair"}
          </Button>
        </DialogActions>
      </form>
    </ClosableDialog>
  );
}

AddPairDialog.propTypes = {
  queueId: PropTypes.string.isRequired,
  queue: PropTypes.object,
  onAdded: PropTypes.func,
  onClose: PropTypes.func.isRequired,
};
