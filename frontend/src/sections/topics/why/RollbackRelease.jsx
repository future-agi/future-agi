import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import SideDrawer from "src/components/side-drawer";
import { enqueueSnackbar } from "src/components/snackbar";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import WhyDelta from "./WhyDelta";
import { rollbackMarker, rollbackRecorded } from "./releaseRollback";
import { restoreElsewhere, restoreRow } from "./restorePlan";
import { recordMarker, useWhyMarkers, whyKeys } from "./whyApi";

// "Restore Agent 1.8": the verdict's button when an agent release caused a
// change for the worse. Its drawer says what rolling back should bring the
// number to. The release ships from wherever the agent is deployed, so the
// rollback is made there; once it is out, the drawer records it as a
// release marker, the way the product records any rollback. Once one is
// recorded, the button stays as a disabled "Rollback recorded": the page
// knows it was recorded, not that the rollback is live.

const LANDS = "Made where the agent is deployed";
// Recording the rollback writes a release marker, which the server refuses
// Viewers, as the release drawer says for the same write.
const VIEWER_CANT_RECORD =
  "Viewers can read this but can't record the rollback.";

function Row({ name, children, testId, secondary = false }) {
  return (
    <Stack
      direction="row"
      alignItems="baseline"
      justifyContent="space-between"
      gap={2}
      data-testid={testId}
    >
      <Typography
        variant="s1"
        sx={{ minWidth: 0, color: secondary ? "text.secondary" : undefined }}
        noWrap
      >
        {name}
      </Typography>
      {children}
    </Stack>
  );
}

Row.propTypes = {
  name: PropTypes.string.isRequired,
  children: PropTypes.node,
  testId: PropTypes.string,
  secondary: PropTypes.bool,
};

export function RollbackReleaseDrawer({
  open,
  onClose,
  action,
  explanation,
  projectId,
  onRecorded,
}) {
  const titleId = useId();
  const queryClient = useQueryClient();
  const canEdit = useCanStartRuns();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const { previous } = action.release;
  const row = restoreRow(explanation);
  const others = restoreElsewhere(explanation, { verb: "rolling back" });

  const close = () => {
    if (busy) return;
    setError("");
    onClose();
  };

  const record = async () => {
    if (busy || !projectId || !canEdit) return;
    setBusy(true);
    setError("");
    try {
      await recordMarker(
        rollbackMarker(projectId, action.release, new Date().toISOString()),
      );
      // Every list of the project's releases reads again, so the charts
      // draw the rollback and the button reads it as recorded.
      queryClient.invalidateQueries({
        queryKey: whyKeys.projectMarkers(projectId),
      });
      enqueueSnackbar(`Recorded the rollback to ${previous}`, {
        variant: "success",
      });
      onRecorded?.();
      setBusy(false);
      onClose();
    } catch (err) {
      setBusy(false);
      setError(
        actionErrorMessage(err, {
          fallback: `Couldn't record the rollback to ${previous}.`,
        }),
      );
    }
  };

  return (
    <SideDrawer
      open={open}
      onClose={close}
      size="sm"
      PaperProps={{ "aria-labelledby": titleId }}
    >
      <Stack
        gap={2.5}
        sx={{ p: 3, minHeight: 0, height: "100%", overflowY: "auto" }}
        data-testid="why-rollback-drawer"
      >
        <Stack direction="row" alignItems="flex-start" gap={1}>
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography id={titleId} variant="m3" component="h2">
              {action.label}
            </Typography>
            <Typography variant="s1" sx={{ color: "text.secondary" }}>
              {LANDS}
            </Typography>
          </Box>
          <IconButton aria-label="Close" onClick={close}>
            <Iconify icon="solar:close-linear" />
          </IconButton>
        </Stack>
        <Tooltip title="Past sessions stay as they are." describeChild>
          <Typography
            variant="s3"
            tabIndex={0}
            sx={{ color: "text.tertiary", alignSelf: "flex-start" }}
          >
            New sessions only
          </Typography>
        </Tooltip>
        {row && (
          <Stack gap={1} component="section" aria-label="After rolling back">
            <Typography variant="s1" sx={{ fontWeight: 600 }}>
              After rolling back
            </Typography>
            <Row name={row.name} testId="why-rollback-row">
              <Typography
                variant="s1"
                sx={{ fontVariantNumeric: "tabular-nums", flexShrink: 0 }}
              >
                {row.text}
              </Typography>
            </Row>
            {others?.rows.map((other) => (
              <Row
                key={other.name}
                name={other.name}
                testId="why-rollback-elsewhere"
                secondary
              >
                <Tooltip title={other.tip} describeChild>
                  <Box component="span" tabIndex={0} sx={{ flexShrink: 0 }}>
                    {other.chip ? (
                      <WhyDelta change={other.chip} worse={other.worse} />
                    ) : (
                      <Typography
                        variant="s1"
                        component="span"
                        sx={{ color: "text.tertiary" }}
                      >
                        –
                      </Typography>
                    )}
                  </Box>
                </Tooltip>
              </Row>
            ))}
            {others?.net && (
              <Typography variant="s1" sx={{ color: "text.secondary" }}>
                {`Net: ${others.net}`}
              </Typography>
            )}
          </Stack>
        )}
        <Alert severity="info" data-testid="why-rollback-where">
          {canEdit
            ? `Roll back to ${previous} where the agent is deployed; this page can't change it. Once it is out, record it here: the charts and new explanations then show the rollback.`
            : `Roll back to ${previous} where the agent is deployed; this page can't change it.`}
        </Alert>
        {error && (
          <Alert severity="error" data-testid="why-rollback-error">
            {error}
          </Alert>
        )}
        {!canEdit && (
          <Typography
            variant="s3"
            sx={{ color: "text.secondary" }}
            data-testid="why-rollback-viewer-reason"
          >
            {VIEWER_CANT_RECORD}
          </Typography>
        )}
        <Stack
          direction="row"
          justifyContent="flex-end"
          gap={1}
          sx={{ mt: "auto" }}
        >
          <Button color="inherit" disabled={busy} onClick={close}>
            Cancel
          </Button>
          <Tooltip title={canEdit ? "" : VIEWER_CANT_RECORD} describeChild>
            {/* Focusable, so the reason shows from the keyboard too. */}
            <Box component="span" tabIndex={canEdit ? undefined : 0}>
              <Button
                variant="contained"
                color="primary"
                disabled={busy || !projectId || !canEdit}
                onClick={record}
              >
                {busy ? "Recording…" : "Record rollback"}
              </Button>
            </Box>
          </Tooltip>
        </Stack>
      </Stack>
    </SideDrawer>
  );
}

RollbackReleaseDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  /** rollbackReleaseAction(result): `{ id, label, tip, release }`. */
  action: PropTypes.object.isRequired,
  /** The completed explanation, for the rows the drawer names. */
  explanation: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  /** Called once the rollback is recorded. */
  onRecorded: PropTypes.func,
};

export default function RollbackReleaseButton({
  action,
  explanation,
  projectId,
  onClicked,
  buttonProps,
}) {
  const [open, setOpen] = useState(false);
  // The project's newest releases, as the Compare menu reads them.
  const markers = useWhyMarkers(projectId, { recent: true });
  const recorded = rollbackRecorded(markers.data, action.release);
  if (recorded) {
    return (
      <Tooltip
        title={`The rollback to ${action.release.previous} is recorded`}
        describeChild
      >
        {/* Focusable, so the reason shows from the keyboard too. */}
        <Box component="span" tabIndex={0}>
          <Button
            {...buttonProps}
            disabled
            startIcon={<Iconify icon="solar:check-circle-linear" width={14} />}
          >
            Rollback recorded
          </Button>
        </Box>
      </Tooltip>
    );
  }
  return (
    <>
      <Tooltip title={action.tip} describeChild arrow>
        <Button
          {...buttonProps}
          onClick={() => {
            onClicked?.(action.id);
            setOpen(true);
          }}
        >
          {action.label}
        </Button>
      </Tooltip>
      {open && (
        <RollbackReleaseDrawer
          open={open}
          onClose={() => setOpen(false)}
          action={action}
          explanation={explanation}
          projectId={projectId}
        />
      )}
    </>
  );
}

RollbackReleaseButton.propTypes = {
  /** rollbackReleaseAction(result): `{ id, label, tip, release }`. */
  action: PropTypes.shape({
    id: PropTypes.string.isRequired,
    label: PropTypes.string.isRequired,
    tip: PropTypes.string,
    release: PropTypes.shape({
      current: PropTypes.string.isRequired,
      previous: PropTypes.string.isRequired,
      at: PropTypes.string,
    }).isRequired,
  }).isRequired,
  explanation: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  /** Called with the action's id when it is clicked. */
  onClicked: PropTypes.func,
  /** The verdict button's shared props (size, variant, test id). */
  buttonProps: PropTypes.object,
};
