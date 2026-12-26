import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import Skeleton from "@mui/material/Skeleton";
import Typography from "@mui/material/Typography";

import { useMCPStatus } from "../mcp/hooks/useMCPConfig";
import { KeyValueList, SettingsPanel } from "./ui";

// Whether SIEM export is on is the deployment's own switch, read from the MCP
// status (features.siem_export). Loading is a skeleton value; an unknown
// status is an error with Try again, never claimed as off.
export default function SiemExportPanel({ gatewayId, hosted = false }) {
  const { data, isLoading, refetch } = useMCPStatus(gatewayId);
  const flag = data?.features?.siem_export;
  const known = typeof flag === "boolean";

  let body;
  if (known) {
    const add =
      "Add a destination under Connectors & MCP when MCP is enabled to send audit events.";
    const note = flag
      ? hosted
        ? add
        : `${add} They leave when the operator runs python manage.py agentcc_siem_deliver regularly. Nothing runs it by itself.`
      : hosted
        ? "SIEM export is controlled at the deployment level and is currently off for this hosted gateway."
        : "To turn it on, set AGENTCC_SIEM_EXPORT_ENABLED=true for the platform and restart it.";
    body = (
      <>
        <KeyValueList
          rows={[{ label: "Status", value: flag ? "On" : "Off" }]}
        />
        <Typography typography="s3" color="text.secondary" sx={{ mt: 1 }}>
          {note}
        </Typography>
      </>
    );
  } else if (isLoading) {
    body = (
      <KeyValueList
        rows={[
          {
            label: "Status",
            value: (
              <Skeleton
                width={48}
                role="status"
                aria-label="Checking SIEM export status"
              />
            ),
          },
        ]}
      />
    );
  } else {
    body = (
      <Alert
        severity="error"
        action={
          refetch && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() => refetch()}
            >
              Try again
            </Button>
          )
        }
      >
        The SIEM export status could not be checked right now.
      </Alert>
    );
  }

  return (
    <SettingsPanel
      title="SIEM export"
      description="Whether this deployment can send audit events to your SIEM."
      testId="gateway-siem-export"
    >
      {body}
    </SettingsPanel>
  );
}

SiemExportPanel.propTypes = {
  gatewayId: PropTypes.string,
  hosted: PropTypes.bool,
};
