import React, { useState } from "react";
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
  normalizeLogStorageMode,
} from "src/sections/settings/BillingV2/retentionConstants";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { refreshGatewayConfig } from "../providers/hooks/useGatewayConfig";

const SAVES_NOW =
  "Saves now, separately from Save and activate. Applies to new requests.";
const GATEWAY_LOGS_NOTHING =
  "This gateway does not log requests, so nothing is stored in any mode.";

// Gateway request log storage (Standalone and Cloud). It shows the mode that
// is applied, from the gateway config that the logging-off banner reads too:
// the retention settings alone do not know a mode set in the organization's
// config. A mode that could not be read is never shown as a choice.
export default function GatewayLogStorage({ gatewayConfigQuery }) {
  const { canEdit } = useGatewayAdmin();
  const queryClient = useQueryClient();
  // The mode being saved, until the config is read again.
  const [savingMode, setSavingMode] = useState(null);

  const { data: config, isError, isPending, refetch } = gatewayConfigQuery;
  const applied = config?.gateway_log_storage_mode;
  const unread = isError || (!isPending && !applied);
  const mode = savingMode ?? (applied ? normalizeLogStorageMode(applied) : "");
  const storesNothing =
    config?.logging?.request_logging === false && mode !== "off";

  const save = async (event) => {
    const nextMode = event.target.value;
    setSavingMode(nextMode);
    try {
      await axiosInstance.post(getBillingV2Endpoint("retentionUpdate"), {
        gateway_log_storage_mode: nextMode,
      });
      await refreshGatewayConfig(queryClient);
      enqueueSnackbar("Gateway request log storage updated", {
        variant: "success",
      });
    } catch {
      enqueueSnackbar("Failed to update gateway request log storage", {
        variant: "error",
      });
    } finally {
      setSavingMode(null);
    }
  };

  return (
    <Box
      data-testid="gateway-log-storage-section"
      sx={{ mb: 3, pb: 3, borderBottom: "1px solid", borderColor: "divider" }}
    >
      <Typography variant="m3" component="h4" sx={{ mb: 1 }}>
        Gateway request log storage
      </Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        Control whether gateway requests are stored for Logs, Sessions, and
        Analytics.
      </Typography>
      {unread ? (
        <Alert
          severity="error"
          action={
            <Button color="inherit" size="small" onClick={() => refetch()}>
              Try again
            </Button>
          }
        >
          The log storage mode could not be read.
        </Alert>
      ) : (
        <TextField
          select
          size="small"
          label="Log storage mode"
          value={mode}
          onChange={save}
          disabled={!canEdit || isPending || savingMode !== null}
          inputProps={{ "data-testid": "gateway-log-storage-mode-select" }}
          helperText={storesNothing ? GATEWAY_LOGS_NOTHING : SAVES_NOW}
          sx={{ minWidth: 320 }}
        >
          {DEFAULT_GATEWAY_LOG_STORAGE_OPTIONS.map((option) => (
            <MenuItem key={option.key} value={option.key}>
              {option.key === "off"
                ? "Off: do not store request logs"
                : option.label}
            </MenuItem>
          ))}
        </TextField>
      )}
    </Box>
  );
}

GatewayLogStorage.propTypes = {
  gatewayConfigQuery: PropTypes.shape({
    data: PropTypes.object,
    isError: PropTypes.bool,
    isPending: PropTypes.bool,
    refetch: PropTypes.func,
  }).isRequired,
};
