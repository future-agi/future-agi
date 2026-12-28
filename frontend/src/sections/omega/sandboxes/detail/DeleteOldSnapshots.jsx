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
  lateLine,
  selectOldSnapshots,
  stillOld,
  wrongNumber,
} from "../lib/oldSnapshots";
import { onlyPath, whatTheyHold } from "../lib/snapshotWhat";
import useStartOnce from "./useStartOnce";

const wasOrWere = (n) => (n === 1 ? "was" : "were");
/** Each different reason once. */
const reasons = (list) =>
  [...new Set(list.map(({ error }) => sandboxErrorText(error)))].join(" ");

/** Why some are still there, or may be. */
function failedLine({ failed, unknown, late, left, stopped }) {
  if (failed.length + unknown.length + late.length === 0)
    return `${countSnapshots(left)} ${wasOrWere(left)} not tried: ${sandboxErrorText(stopped)}`;
  const why = stopped ? sandboxErrorText(stopped) : "";
  const isSaid = reasons([...failed, ...unknown]).includes(why);
  return [
    failed.length > 0 &&
      `${countSnapshots(failed.length)} could not be deleted: ${reasons(failed)}`,
    unknown.length > 0 &&
      `It is not known whether ${countSnapshots(unknown.length)} ${wasOrWere(unknown.length)} deleted: ${reasons(unknown)}`,
    late.length > 0 && lateLine(countSnapshots(late.length)),
    left > 0 &&
      `The other ${left} ${wasOrWere(left)} not tried${isSaid ? "." : `: ${why}`}`,
  ]
    .filter(Boolean)
    .join(" ");
}

const isUnfinished = (result) =>
  Boolean(result) &&
  result.failed.length +
    result.unknown.length +
    result.late.length +
    result.left >
    0;

/** The list could not be read. `before`: what the earlier tries have done. */
const unreadLine = ({ deleted, unknown }) => {
  if (unknown) return "The list of snapshots could not be read.";
  const more = deleted > 0 ? "more " : "";
  return `The list of snapshots could not be read, so nothing ${more}was deleted.`;
};

function DeleteOldDialog({ sandbox, chosen, numbers, snapshots, onClose }) {
  const { enqueueSnackbar } = useSnackbar();
  // Null while the list is read, before anything is deleted.
  const [progress, setProgress] = useState(null);
  const [before, setBefore] = useState({ deleted: 0, unknown: false });
  // Never more than was chosen: a snapshot taken since is not added.
  const { targets } = stillOld(chosen, snapshots, numbers);
  const remove = useSandboxMutation(
    async (api) => {
      const list = () => api.snapshots(sandbox.id);
      setProgress(null);
      // The list on the page may be old, and this can't be undone.
      const now = stillOld(targets, await list(), numbers);
      // The oldest first, so that the newer ones are left when it stops.
      const result = await deleteEach([...now.targets].reverse(), {
        remove: (snapshot) => api.deleteSnapshot(sandbox.id, snapshot.id),
        list,
        onProgress: (index) =>
          setProgress({ at: index + 1, of: now.targets.length }),
      });
      return { ...result, gone: result.gone + now.gone, kept: now.kept };
    },
    {
      onSuccess: (result) => {
        if (isUnfinished(result)) {
          setBefore(({ deleted }) => ({
            deleted: deleted + result.deleted,
            unknown: result.unknown.length + result.late.length > 0,
          }));
          return;
        }
        enqueueSnackbar(deletedLine(result), {
          variant: result.kept > 0 ? "info" : "success",
        });
        onClose();
      },
    },
  );
  const start = useStartOnce(remove);
  const unfinished = isUnfinished(remove.data);
  const oldest = targets[targets.length - 1];
  const total = countSnapshots(targets.length);
  const held = whatTheyHold(targets);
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
            {held &&
              (targets.length === 1 ? `It is ${held.slice(2)}. ` : `${held}. `)}
            This can&apos;t be undone.
          </Typography>
        )}
        {remove.isPending && (
          <Typography typography="s1" color="text.secondary" role="status">
            {progress
              ? `Deleting ${progress.at} of ${progress.of}…`
              : "Checking the list…"}
          </Typography>
        )}
        {unfinished && !remove.isPending && (
          <Alert severity="error" data-testid="snapshot-prune-error">
            {[deletedLine(remove.data), failedLine(remove.data)]
              .filter(Boolean)
              .join(" ")}
          </Alert>
        )}
        {remove.error && (
          <Alert severity="error" data-testid="snapshot-prune-error">
            {unreadLine(before)} {sandboxErrorText(remove.error)}
          </Alert>
        )}
      </DialogContent>
      <DialogActions>
        <Button color="inherit" onClick={onClose} disabled={remove.isPending}>
          {unfinished || targets.length === 0 ? "Close" : "Cancel"}
        </Button>
        {targets.length > 0 && (
          <LoadingButton
            variant="contained"
            color="error"
            loading={remove.isPending}
            onClick={start}
            data-testid="snapshot-prune-confirm"
          >
            {unfinished || remove.error ? "Try again" : `Delete ${total}`}
          </LoadingButton>
        )}
      </DialogActions>
    </ClosableDialog>
  );
}

DeleteOldDialog.propTypes = {
  sandbox: PropTypes.object.isRequired,
  chosen: PropTypes.array.isRequired,
  numbers: PropTypes.shape({
    olderThanDays: PropTypes.string,
    keepNewest: PropTypes.string,
  }).isRequired,
  snapshots: PropTypes.array.isRequired,
  onClose: PropTypes.func.isRequired,
};

/**
 * Deletes old snapshots once, when asked. Nothing is saved for later: snapshots
 * taken afterwards stay until they expire or somebody deletes them.
 */
export default function DeleteOldSnapshots({ sandbox, snapshots }) {
  const [numbers, setNumbers] = useState({ olderThanDays: "", keepNewest: "" });
  // What was chosen when the question was asked, and by which numbers.
  const [asked, setAsked] = useState(null);
  const wrong = wrongNumber(numbers);
  const old = useMemo(
    () => (wrong ? [] : selectOldSnapshots(snapshots, numbers)),
    [snapshots, numbers, wrong],
  );
  const filled = numbers.olderThanDays !== "" || numbers.keepNewest !== "";
  const write = (name) => (event) => {
    const { value } = event.target;
    setNumbers((before) => ({ ...before, [name]: value }));
  };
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
        label="Older than (days)"
        value={numbers.olderThanDays}
        onChange={write("olderThanDays")}
        inputProps={{
          inputMode: "decimal",
          "data-testid": "snapshot-retention-ttl",
        }}
        sx={{ width: 150 }}
      />
      <TextField
        size="small"
        label="Always keep the newest"
        value={numbers.keepNewest}
        onChange={write("keepNewest")}
        inputProps={{
          inputMode: "numeric",
          "data-testid": "snapshot-retention-keep",
        }}
        sx={{ width: 180 }}
      />
      <Button
        size="small"
        variant="outlined"
        color="warning"
        disabled={old.length === 0}
        onClick={() => setAsked({ chosen: old, numbers })}
        data-testid="snapshot-retention-apply"
      >
        {old.length > 0 ? `Delete ${countSnapshots(old.length)}` : "Delete"}
      </Button>
      <Typography
        typography="s2"
        color={wrong ? "error.main" : "text.secondary"}
        data-testid="snapshot-retention-note"
        sx={{ flexBasis: "100%" }}
      >
        {wrong ||
          (filled && old.length === 0
            ? "No snapshot matches this."
            : "This happens once. Snapshots taken later are not deleted by it.")}
        {!wrong &&
          snapshots.some(onlyPath) &&
          " The newest are counted for each folder by itself, and for those of everything."}
      </Typography>
      {asked && (
        <DeleteOldDialog
          sandbox={sandbox}
          chosen={asked.chosen}
          numbers={asked.numbers}
          snapshots={snapshots}
          onClose={() => setAsked(null)}
        />
      )}
    </Box>
  );
}

DeleteOldSnapshots.propTypes = {
  sandbox: PropTypes.object.isRequired,
  snapshots: PropTypes.array.isRequired,
};
