import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import { GatewayStatusChip } from "../../components/frame";
import StatTile from "../components/StatTile";
import { formatBytesLabel } from "./firewallSchema";

function getPostureBadge(scanning, flowControl) {
  const hasAnyScan =
    scanning.descriptions !== "off" ||
    scanning.scanArguments ||
    scanning.scanResults ||
    scanning.pii.enabled ||
    scanning.secrets.enabled ||
    scanning.webhooks.length > 0;

  if (!hasAnyScan && flowControl.mode === "off") {
    return { tone: "neutral", label: "Monitoring off" };
  }
  if (scanning.shadow && flowControl.mode !== "enforce") {
    return { tone: "warning", label: "Shadow mode" };
  }
  return { tone: "healthy", label: "Enforcing live" };
}

export default function FirewallSummaryStrip({ firewall }) {
  const { scanning, policy, flowControl, shaping } = firewall;
  const badge = getPostureBadge(scanning, flowControl);

  const activeShields = [];
  if (
    scanning.promptInjectionMode !== "off" &&
    (scanning.descriptions !== "off" ||
      scanning.scanArguments ||
      scanning.scanResults)
  ) {
    activeShields.push("Injection");
  }
  if (scanning.pii.enabled) {
    activeShields.push(`PII (${scanning.pii.action})`);
  }
  if (scanning.secrets.enabled) {
    activeShields.push(`Secrets (${scanning.secrets.action})`);
  }

  const ruleCount = (policy.rules || []).length;
  const comboCount = (policy.combos || []).length;
  const webhookCount = (scanning.webhooks || []).length;
  const overrideCount = (shaping.overrides || []).length;
  const budgetText = formatBytesLabel(shaping.defaultBudgetBytes);

  const flowLabelMap = {
    off: "Off",
    shadow: "Shadow",
    enforce: `Enforce (${flowControl.onEgressAfterTaint})`,
  };

  return (
    <Box sx={{ mb: 3 }} data-testid="mcp-firewall-summary">
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "center" }}
        justifyContent="space-between"
        spacing={1}
        sx={{ mb: 1.5 }}
      >
        <Box>
          <Typography typography="m2" color="text.primary">
            MCP Firewall
          </Typography>
          <Typography typography="s2" color="text.secondary">
            Protect tool discovery, inbound arguments, tool outputs, and
            cross-tool information flow before data reaches your models.
          </Typography>
        </Box>
        <GatewayStatusChip tone={badge.tone} label={badge.label} />
      </Stack>

      <Box
        sx={{
          display: "flex",
          flexWrap: "wrap",
          gap: 1.5,
        }}
      >
        <StatTile
          label="Active shields"
          value={activeShields.length > 0 ? activeShields.length : "None"}
          note={
            activeShields.length > 0
              ? activeShields.join(" · ")
              : "Enable scanning shields below"
          }
        />
        <StatTile
          label="Policy rules"
          value={`${ruleCount} rules · ${comboCount} combos`}
          note={`Destructive prod: ${policy.defaultTier.destructive_prod}`}
        />
        <StatTile
          label="Taint flow control"
          value={flowLabelMap[flowControl.mode] || "Shadow"}
          note="Outbound egress after untrusted read"
        />
        <StatTile
          label="Shaping & webhooks"
          value={
            budgetText
              ? `${budgetText} · ${webhookCount} hooks`
              : `${webhookCount} hooks`
          }
          note={
            overrideCount > 0
              ? `${overrideCount} per-tool shaping overrides`
              : "Default gateway result ceiling"
          }
        />
      </Box>
    </Box>
  );
}

FirewallSummaryStrip.propTypes = {
  firewall: PropTypes.shape({
    scanning: PropTypes.object.isRequired,
    policy: PropTypes.object.isRequired,
    flowControl: PropTypes.object.isRequired,
    shaping: PropTypes.object.isRequired,
  }).isRequired,
};
