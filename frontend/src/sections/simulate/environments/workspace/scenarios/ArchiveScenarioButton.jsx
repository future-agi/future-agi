import PropTypes from "prop-types";
import { useState } from "react";
import { Button, Popover, Stack, TextField, Typography } from "@mui/material";
import { useSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import { ARCHIVE_REASON_MAX } from "src/api/simulate-environments/scenarios";
import { useArchiveScenario } from "src/api/simulate-environments/scenariosHooks";
import { refusalText } from "../evals/refusalText";
import { LIFECYCLE_COPY, isArchived } from "./scenarios.constants";
import { isRunnable } from "./lifecycleView";

const COPY = LIFECYCLE_COPY.archive;

const errorText = (error, fallback) =>
  COPY.errors[error?.error] ?? refusalText(error, fallback);

// Archive (with an optional note) or Restore one scenario. `onChanged` gets the scenario's new lifecycle.
// Pass `children` as a render prop when another trigger (e.g. a row menu) owns the button chrome.
export default function ArchiveScenarioButton({
  envId,
  row,
  onChanged,
  children,
}) {
  const { enqueueSnackbar } = useSnackbar();
  const [anchor, setAnchor] = useState(null);
  const [note, setNote] = useState("");
  const mutation = useArchiveScenario(envId);
  const archived = isArchived(row);
  // A scenario only the unsaved changes add can't be archived; it is removed instead.
  const canArchive = Boolean(
    row?.lifecycle && row.scenarioKey && row.draftChange !== "added",
  );

  const run = async (restore) => {
    try {
      const result = await mutation.mutateAsync({
        key: row.scenarioKey,
        reason: note,
        restore,
      });
      setAnchor(null);
      setNote("");
      onChanged?.(result.lifecycle);
      // Back in the saved version isn't the same as running: an unproved one is still held.
      const held = restore && result.live && !isRunnable(result.lifecycle);
      let said = COPY.archived;
      if (restore) said = result.live ? COPY.restoredLive : COPY.restoredDraft;
      if (held) said = COPY.restoredHeld;
      enqueueSnackbar(said, { variant: held ? "warning" : "success" });
    } catch (error) {
      enqueueSnackbar(
        errorText(error, restore ? COPY.restoreFailed : COPY.archiveFailed),
        { variant: "error" },
      );
    }
  };

  const triggerArchiveOrRestore = (anchorElement) => {
    if (!canArchive) return;
    if (archived) {
      run(true);
      return;
    }
    setAnchor(anchorElement);
  };

  const popover = (
    <Popover
      open={Boolean(anchor)}
      anchorEl={anchor}
      onClose={() => setAnchor(null)}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
    >
      <Stack spacing={1.5} sx={{ p: 2, width: 320 }}>
        <Typography sx={{ typography: "m3", fontWeight: "fontWeightSemiBold" }}>
          {COPY.title}
        </Typography>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {COPY.body}
        </Typography>
        <TextField
          size="small"
          label={COPY.note}
          value={note}
          onChange={(event) => setNote(event.target.value)}
          inputProps={{ maxLength: ARCHIVE_REASON_MAX }}
        />
        <Stack direction="row" spacing={1} justifyContent="flex-end">
          <Button size="small" color="inherit" onClick={() => setAnchor(null)}>
            {COPY.cancel}
          </Button>
          <Button
            size="small"
            variant="contained"
            disabled={mutation.isPending}
            onClick={() => run(false)}
          >
            {COPY.action}
          </Button>
        </Stack>
      </Stack>
    </Popover>
  );

  if (typeof children === "function") {
    return (
      <>
        {children({
          canArchive,
          triggerArchiveOrRestore,
        })}
        {popover}
      </>
    );
  }

  if (!canArchive) return null;

  if (archived) {
    return (
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        disabled={mutation.isPending}
        onClick={() => run(true)}
        startIcon={<Iconify icon="solar:restart-linear" width={14} />}
        sx={{ flexShrink: 0 }}
      >
        {COPY.restore}
      </Button>
    );
  }

  return (
    <>
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        onClick={(event) => setAnchor(event.currentTarget)}
        startIcon={<Iconify icon="solar:archive-linear" width={14} />}
        sx={{ flexShrink: 0 }}
      >
        {COPY.action}
      </Button>
      {popover}
    </>
  );
}

ArchiveScenarioButton.propTypes = {
  envId: PropTypes.string,
  row: PropTypes.object,
  onChanged: PropTypes.func,
  children: PropTypes.func,
};
