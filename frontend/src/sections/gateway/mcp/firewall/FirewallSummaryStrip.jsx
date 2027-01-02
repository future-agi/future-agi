import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import { GatewayStatusChip } from "../../components/frame";
import StatTile from "../components/StatTile";
import { formatBytesLabel, mergeAttachedChecks } from "./firewallSchema";

function isStageActive(stage) {
  return Boolean(
    stage?.promptInjection?.enabled ||
      stage?.mcpsec?.enabled ||
      stage?.pii?.enabled ||
      stage?.secrets?.enabled ||
      (stage?.attachedChecks?.length || 0) > 0,
  );
}

// Separates scanning posture and flow-control posture (P2-8): never shows
// "Enforcing live" when either scanning or flow control is in shadow mode.
function getPostureBadge(scanning, flowControl) {
  const scanningActive =
    scanning.descriptions !== "off" ||
    isStageActive(scanning.arguments) ||
    isStageActive(scanning.results);
  const flowActive = flowControl.mode !== "off";

  if (!scanningActive && !flowActive) {
    return { tone: "neutral", label: "Monitoring off" };
  }

  const scanningEnforcing = scanningActive && !scanning.shadow;
  const scanningShadow = scanningActive && scanning.shadow;
  const flowEnforcing = flowControl.mode === "enforce";
  const flowShadow = flowControl.mode === "shadow";

  const anyEnforcing = scanningEnforcing || flowEnforcing;
  const anyShadow = scanningShadow || flowShadow;

  if (anyEnforcing && anyShadow) {
    return { tone: "warning", label: "Mixed (Shadow + Enforcing)" };
  }
  if (anyEnforcing) {
    return { tone: "healthy", label: "Enforcing live" };
  }
  return { tone: "warning", label: "Shadow mode" };
}

export default function FirewallSummaryStrip({ firewall }) {
  const { scanning, policy, flowControl, shaping } = firewall;
  const badge = getPostureBadge(scanning, flowControl);

  const activeShields = [];
  if (
    scanning.descriptions !== "off" ||
    scanning.arguments.promptInjection.enabled ||
    scanning.results.promptInjection.enabled
  ) {
    activeShields.push("Injection");
  }
  if (scanning.arguments.mcpsec.enabled || scanning.results.mcpsec.enabled) {
    activeShields.push("MCPSec");
  }
  if (scanning.arguments.pii.enabled || scanning.results.pii.enabled) {
    activeShields.push("PII");
  }
  if (scanning.arguments.secrets.enabled || scanning.results.secrets.enabled) {
    activeShields.push("Secrets");
  }

  const attachedChecks = mergeAttachedChecks(
    scanning.arguments.attachedChecks,
    scanning.results.attachedChecks,
  );
  const ruleCount = (policy.rules || []).length;
  const comboCount = (policy.combos || []).length;
  const overrideCount = (shaping.overrides || []).length;
  const budgetText = formatBytesLabel(shaping.defaultBudgetBytes);

  const scanningPostureText = scanning.shadow ? "Shadow" : "Enforcing";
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
          value={
            activeShields.length > 0
              ? `${activeShields.length} · ${scanningPostureText}`
              : "None"
          }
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
          label="Shaping & org checks"
          value={
            budgetText
              ? `${budgetText} · ${attachedChecks.length} checks`
              : `${attachedChecks.length} checks`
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
