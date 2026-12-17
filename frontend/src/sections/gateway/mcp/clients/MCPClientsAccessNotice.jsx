import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Alert from "@mui/material/Alert";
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
  return (
    <>
      {clientStatusKnown && canEdit ? (
        <Box
          data-testid="mcp-clients-off-admin"
          sx={{
            maxWidth: 640,
            minWidth: 0,
            overflowWrap: "anywhere",
          }}
        >
          <Typography>{CLIENTS_OFF_ADMIN_LINE}</Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
            {CLIENTS_OFF_ADMIN_REMEDY}
          </Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
            {CLIENTS_SETUP_DOCS}
          </Typography>
        </Box>
      ) : clientStatusKnown || fetchStatus === "fetching" ? (
        <Typography>
          {clientStatusKnown
            ? CLIENTS_OFF_MEMBER_LINE
            : "Checking MCP client status."}
        </Typography>
      ) : (
        // The page's one error style. Status errors and unreachable gateways
        // already have a retry in the banner.
        <Alert
          severity="error"
          action={
            !statusError &&
            !unreachable &&
            fetchStatus === "idle" &&
            refetchStatus ? (
              <Button
                variant="outlined"
                color="inherit"
                onClick={() => refetchStatus()}
              >
                Try again
              </Button>
            ) : undefined
          }
        >
          MCP client status could not be checked.
        </Alert>
      )}
    </>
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
