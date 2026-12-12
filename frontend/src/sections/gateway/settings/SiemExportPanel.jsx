import React from "react";
import PropTypes from "prop-types";
import Typography from "@mui/material/Typography";

import { useMCPStatus } from "../mcp/hooks/useMCPConfig";
import { KeyValueList, SettingsPanel } from "./ui";

// Whether SIEM export is on is the deployment's own switch, read from the MCP
// status (features.siem_export). Loading, off (hosted vs self-hosted), on, and
// unknown states each use accurate copy without claiming an unchecked status is off.
export default function SiemExportPanel({ gatewayId, hosted = false }) {
  const { data, isLoading } = useMCPStatus(gatewayId);
  const flag = data?.features?.siem_export;
  const known = typeof flag === "boolean";

  let value = "Could not be checked";
  let note =
    "The deployment SIEM export status could not be checked right now. Refresh or verify gateway connectivity.";

  if (known) {
    if (flag) {
      value = "On";
      note =
        "Add a destination under MCP when MCP is enabled to send audit events.";
    } else {
      value = "Off";
      note = hosted
        ? "SIEM export is controlled at the deployment level and is currently off for this hosted gateway."
        : "To turn it on, set AGENTCC_SIEM_EXPORT_ENABLED=true for the platform and restart it.";
    }
  } else if (isLoading) {
    value = "Checking...";
    note = "Checking deployment SIEM export status.";
  }

  return (
    <SettingsPanel
      title="SIEM export"
      description="Whether this deployment can send audit events to your SIEM."
      testId="gateway-siem-export"
    >
      <KeyValueList rows={[{ label: "SIEM export", value }]} />
      <Typography typography="s2" color="text.secondary" sx={{ mt: 1 }}>
        {note}
      </Typography>
    </SettingsPanel>
  );
}

SiemExportPanel.propTypes = {
  gatewayId: PropTypes.string,
  hosted: PropTypes.bool,
};
