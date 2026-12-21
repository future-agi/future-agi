import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import {
  CLIENTS_OFF_ADMIN_LINE,
  CLIENTS_OFF_ADMIN_REMEDY,
  CLIENTS_OFF_MEMBER_LINE,
  CLIENTS_SETUP_DOCS,
} from "./clientStatus";

/** Notice shown instead of MCPClientsTab when client OAuth is off or unknown. */
export function MCPClientsBlockedNotice({
  clientStatusKnown,
  canEdit,
  fetchStatus,
  statusError,
  unreachable,
  refetchStatus,
}) {
  // Status errors and unreachable gateways already have a retry in the banner.
  const retry =
    !clientStatusKnown &&
    !statusError &&
    !unreachable &&
    fetchStatus === "idle" &&
    refetchStatus ? (
      <Button
        variant="outlined"
        size="small"
        color="inherit"
        onClick={() => refetchStatus()}
      >
        Try again
      </Button>
    ) : undefined;
  if (clientStatusKnown && canEdit) {
    return (
      <Alert
        severity="info"
        data-testid="mcp-clients-off-admin"
        sx={{ maxWidth: 640, minWidth: 0, overflowWrap: "anywhere" }}
      >
        <AlertTitle>{CLIENTS_OFF_ADMIN_LINE}</AlertTitle>
        <Typography typography="s2">{CLIENTS_OFF_ADMIN_REMEDY}</Typography>
        <Typography typography="s2" sx={{ mt: 0.5 }}>
          {CLIENTS_SETUP_DOCS}
        </Typography>
      </Alert>
    );
  }
  const failed = !clientStatusKnown && fetchStatus !== "fetching";
  return (
    <Alert
      severity={failed ? "error" : "info"}
      action={retry}
      sx={{ maxWidth: 640, minWidth: 0, overflowWrap: "anywhere" }}
    >
      {clientStatusKnown
        ? CLIENTS_OFF_MEMBER_LINE
        : fetchStatus === "fetching"
          ? "Checking MCP client status."
          : "MCP client status could not be checked."}
    </Alert>
  );
}

MCPClientsBlockedNotice.propTypes = {
  clientStatusKnown: PropTypes.bool,
  canEdit: PropTypes.bool,
  fetchStatus: PropTypes.string,
  statusError: PropTypes.bool,
  unreachable: PropTypes.bool,
  refetchStatus: PropTypes.func,
};
