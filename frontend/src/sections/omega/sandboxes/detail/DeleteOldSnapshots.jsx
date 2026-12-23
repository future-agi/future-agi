import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import { useSnackbar } from "notistack";

import { ClosableDialog } from "src/components/custom-dialog";

import { useSandboxMutation } from "../api/queries";
import { formatDateTime } from "../lib/format";
import { sandboxErrorText } from "../lib/offerCopy";
import {
  countSnapshots,
  deletedLine,
  deleteEach,
  selectOldSnapshots,
} from "../lib/oldSnapshots";

function DeleteOldDialog({ sandbox, chosen, snapshots, onClose }) {
  const { enqueueSnackbar } = useSnackbar();
  const [progress, setProgress] = useState({ at: 1, of: 1 });
  // Only what was chosen, and of that only what is still there: a teammate may
  // have deleted some since, and a new snapshot is never added.
  const there = new Set(snapshots.map((snapshot) => snapshot.id));
  const targets = chosen.filter((snapshot) => there.has(snapshot.id));
  const remove = useSandboxMutation(
    (api) =>
      deleteEach(
        targets,
        (snapshot) => api.deleteSnapshot(sandbox.id, snapshot.id),
        (index) => setProgress({ at: index + 1, of: targets.length }),
      ),
    {
      onSuccess: (result) => {
        if (result.failed.length > 0) return;
        enqueueSnackbar(deletedLine(result), { variant: "success" });
        onClose();
      },
    },
  );
  const failed = remove.data?.failed ?? [];
  const oldest = targets[targets.length - 1];
  const total = countSnapshots(targets.length);
  return (
    <ClosableDialog
      open
      onClose={remove.isPending ? undefined : onClose}
      maxWidth="xs"
      fullWidth
      data-testid="snapshot-prune-dialog"
    >
      <DialogTitle sx={{ typography: "m3" }}>
        {targets.length > 0 ? `Delete ${total}?` : "Nothing left to delete"}
      </DialogTitle>
      <DialogContent
        sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
      >
        {targets.length > 0 && !remove.isPending && (
          <Typography typography="s1" color="text.secondary">
            {targets.length === 1
              ? `The one from ${formatDateTime(oldest.createdAt)}.`
              : `From ${formatDateTime(oldest.createdAt)} to ${formatDateTime(targets[0].createdAt)}.`}{" "}
            This can&apos;t be undone.
          </Typography>
        )}
        {remove.isPending && (
          <Typography typography="s1" color="text.secondary" role="status">
            Deleting {progress.at} of {progress.of}…
          </Typography>
        )}
        {failed.length > 0 && !remove.isPending && (
          <Alert severity="error" data-testid="snapshot-prune-error">
            {remove.data.deleted + remove.data.gone > 0 &&
              `${deletedLine(remove.data)} `}
            {countSnapshots(failed.length)} could not be deleted:{" "}
            {sandboxErrorText(failed[0].error)}
          </Alert>
        )}
      </DialogContent>
      <DialogActions>
        <Button color="inherit" onClick={onClose} disabled={remove.isPending}>
          {failed.length > 0 || targets.length === 0 ? "Close" : "Cancel"}
        </Button>
        {targets.length > 0 && (
          <LoadingButton
            variant="contained"
            color="error"
            loading={remove.isPending}
            onClick={() => remove.mutate()}
            data-testid="snapshot-prune-confirm"
          >
            {failed.length > 0 ? "Try again" : `Delete ${total}`}
          </LoadingButton>
        )}
      </DialogActions>
    </ClosableDialog>
  );
}

DeleteOldDialog.propTypes = {
  sandbox: PropTypes.object.isRequired,
  chosen: PropTypes.array.isRequired,
  snapshots: PropTypes.array.isRequired,
  onClose: PropTypes.func.isRequired,
};

/**
 * Deletes old snapshots once, when asked. Nothing is saved for later: snapshots
 * taken afterwards stay until they expire or somebody deletes them.
 */
export default function DeleteOldSnapshots({ sandbox, snapshots }) {
  const [olderThanDays, setOlderThanDays] = useState("");
  const [keepNewest, setKeepNewest] = useState("");
  const [chosen, setChosen] = useState(null);
  const old = useMemo(
    () => selectOldSnapshots(snapshots, { olderThanDays, keepNewest }),
    [snapshots, olderThanDays, keepNewest],
  );
  const asked = olderThanDays !== "" || keepNewest !== "";
  return (
    <Box
      data-testid="snapshot-retention-panel"
      sx={{
        display: "flex",
        alignItems: { xs: "flex-start", sm: "center" },
        gap: 1.5,
        flexWrap: "wrap",
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
      }}
    >
      <Typography typography="s2" color="text.secondary">
        Delete old snapshots now
      </Typography>
      <TextField
        size="small"
        type="number"
        label="Older than (days)"
        value={olderThanDays}
        onChange={(event) => setOlderThanDays(event.target.value)}
        inputProps={{ min: 1, "data-testid": "snapshot-retention-ttl" }}
        sx={{ width: 150 }}
      />
      <TextField
        size="small"
        type="number"
        label="Always keep the newest"
        value={keepNewest}
        onChange={(event) => setKeepNewest(event.target.value)}
        inputProps={{ min: 1, "data-testid": "snapshot-retention-keep" }}
        sx={{ width: 180 }}
      />
      <Button
        size="small"
        variant="outlined"
        color="warning"
        disabled={old.length === 0}
        onClick={() => setChosen(old)}
        data-testid="snapshot-retention-apply"
      >
        {old.length > 0 ? `Delete ${countSnapshots(old.length)}` : "Delete"}
      </Button>
      <Typography
        typography="s2"
        color="text.secondary"
        data-testid="snapshot-retention-note"
        sx={{ flexBasis: "100%" }}
      >
        {asked && old.length === 0
          ? "No snapshot matches this."
          : "This happens once. Snapshots taken later are not deleted by it."}
      </Typography>
      {chosen && (
        <DeleteOldDialog
          sandbox={sandbox}
          chosen={chosen}
          snapshots={snapshots}
          onClose={() => setChosen(null)}
        />
      )}
    </Box>
  );
}

DeleteOldSnapshots.propTypes = {
  sandbox: PropTypes.object.isRequired,
  snapshots: PropTypes.array.isRequired,
};
