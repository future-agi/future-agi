import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axiosInstance from "src/utils/axios";
import {
  DEFAULT_GATEWAY_LOG_STORAGE_OPTIONS,
  getBillingV2Endpoint,
  leavesLogModeForGood,
  normalizeLogStorageMode,
  offeredLogStorageOptions,
} from "src/sections/settings/BillingV2/retentionConstants";
import { getErrorMessage } from "../../settings/integrations/utils";
import ConfirmDialog from "../components/ConfirmDialog";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import {
  gatewayConfigRefreshFailed,
  refreshGatewayConfig,
} from "../providers/hooks/useGatewayConfig";

const labelOf = (mode) =>
  DEFAULT_GATEWAY_LOG_STORAGE_OPTIONS.find(({ key }) => key === mode)?.label;

const SAVES_NOW =
  "Saves now, separately from Save and activate. Applies to new requests.";
const READING = "Reading the mode that is applied.";
const NOT_UPDATED = "Failed to update gateway request log storage";
const GATEWAY_LOGS_NOTHING =
  "This gateway does not log requests, so nothing is stored in any mode.";

// Gateway request log storage (Standalone and Cloud). It shows the mode that
// is applied, from the gateway config that the logging-off banner reads too:
// the retention settings alone do not know a mode set in the organization's
// config. A mode that could not be read is never shown as a choice.
//
// The page keeps that config for a while, and the mode can have been changed
// elsewhere since. So the box asks again each time it opens, and shows and takes
// a mode only from that answer.
export default function GatewayLogStorage({
  boxRef = undefined,
  gatewayConfigQuery,
  onFindGateway = undefined,
}) {
  const { canEdit } = useGatewayAdmin();
  const queryClient = useQueryClient();
  // The mode being saved, until the config is read again.
  const [savingMode, setSavingMode] = useState(null);
  const saving = useRef(false);
  // The mode somebody chose instead of one that cannot be chosen again.
  const [leavingFor, setLeavingFor] = useState(null);
  const [asksToLeave, setAsksToLeave] = useState(false);

  const [openedAt] = useState(() => Date.now());

  const {
    data: config,
    dataUpdatedAt = 0,
    errorUpdatedAt = 0,
    isError,
    isFetching,
    isPending,
    refetch,
  } = gatewayConfigQuery;
  const answered = Math.max(dataUpdatedAt, errorUpdatedAt) >= openedAt;
  useEffect(() => {
    if (!isPending && !answered) refetch();
  }, [answered, isPending, refetch]);

  const applied = answered ? config?.gateway_log_storage_mode : undefined;
  const unread = answered && (isError || !applied);
  const appliedMode = applied ? normalizeLogStorageMode(applied) : "";
  const mode = savingMode ?? appliedMode;
  // Only what was read after the last save can say so.
  const storesNothing =
    answered &&
    !isFetching &&
    savingMode === null &&
    config?.logging?.request_logging === false &&
    mode !== "off";
  let helperText = SAVES_NOW;
  if (!answered) helperText = READING;
  else if (storesNothing) helperText = GATEWAY_LOGS_NOTHING;

  const save = async (nextMode) => {
    // The second click of a double click comes before the box is disabled.
    if (saving.current) return;
    saving.current = true;
    setSavingMode(nextMode);
    try {
      await axiosInstance.post(getBillingV2Endpoint("retentionUpdate"), {
        gateway_log_storage_mode: nextMode,
      });
      await refreshGatewayConfig(queryClient);
      const readAgain = !gatewayConfigRefreshFailed(queryClient);
      enqueueSnackbar(
        readAgain
          ? "Gateway request log storage updated"
          : "Gateway request log storage saved, but the applied mode could not be read again",
        { variant: readAgain ? "success" : "warning" },
      );
    } catch (error) {
      // The save can be stored although its answer was lost.
      await refreshGatewayConfig(queryClient);
      enqueueSnackbar(
        error?.statusCode ? getErrorMessage(error, NOT_UPDATED) : NOT_UPDATED,
        { variant: "error" },
      );
    } finally {
      saving.current = false;
      setSavingMode(null);
    }
  };

  return (
    <Box
      ref={boxRef}
      data-testid="gateway-log-storage-section"
      sx={{ mb: 3, pb: 3, borderBottom: "1px solid", borderColor: "divider" }}
    >
      <Typography variant="m3" component="h4" sx={{ mb: 1 }}>
        Gateway request log storage
      </Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        Control whether gateway requests are stored for Logs, Sessions, and
        Analytics. When it is off, webhooks and email alerts for requests,
        errors, guardrails and budgets stop as well.
      </Typography>
      {onFindGateway || unread ? (
        <Alert
          severity="error"
          action={
            <Button
              color="inherit"
              size="small"
              onClick={() => (onFindGateway ? onFindGateway() : refetch())}
            >
              Try again
            </Button>
          }
        >
          {onFindGateway
            ? "No gateway was found, so the log storage mode could not be read."
            : "The log storage mode could not be read."}
        </Alert>
      ) : (
        <TextField
          select
          size="small"
          label="Log storage mode"
          value={mode}
          onChange={(event) => {
            const nextMode = event.target.value;
            if (leavesLogModeForGood(appliedMode, nextMode)) {
              setLeavingFor(nextMode);
              setAsksToLeave(true);
            } else {
              save(nextMode);
            }
          }}
          disabled={!canEdit || !answered || savingMode !== null}
          inputProps={{ "data-testid": "gateway-log-storage-mode-select" }}
          helperText={helperText}
          sx={{ minWidth: 320 }}
        >
          {offeredLogStorageOptions(
            DEFAULT_GATEWAY_LOG_STORAGE_OPTIONS,
            appliedMode,
          ).map((option) => (
            <MenuItem
              key={option.key}
              value={option.key}
              // The select reports no change for the mode it shows. That mode
              // can have been changed elsewhere, so the choice is sent too.
              onClick={option.key === mode ? () => save(option.key) : undefined}
            >
              {option.key === "off"
                ? "Off: do not store request logs"
                : option.label}
            </MenuItem>
          ))}
        </TextField>
      )}
      <ConfirmDialog
        open={asksToLeave}
        title={`Change to ${labelOf(leavingFor)}?`}
        message={`You cannot choose ${labelOf(appliedMode)} again for now. It stores the same as Raw gateway logs at the moment.`}
        confirmLabel="Change mode"
        onClose={() => setAsksToLeave(false)}
        onExited={() => setLeavingFor(null)}
        onConfirm={() => {
          setAsksToLeave(false);
          save(leavingFor);
        }}
      />
    </Box>
  );
}

GatewayLogStorage.propTypes = {
  // For a link that opens the settings at this box.
  boxRef: PropTypes.shape({ current: PropTypes.any }),
  gatewayConfigQuery: PropTypes.shape({
    data: PropTypes.object,
    dataUpdatedAt: PropTypes.number,
    errorUpdatedAt: PropTypes.number,
    isError: PropTypes.bool,
    isFetching: PropTypes.bool,
    isPending: PropTypes.bool,
    refetch: PropTypes.func,
  }).isRequired,
  // Looks for the gateway again; set only when there is none to ask.
  onFindGateway: PropTypes.func,
};
