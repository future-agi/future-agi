import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import { GatewayStatusChip } from "../../components/frame";
import StatTile from "../components/StatTile";
import {
  deriveStageState,
  formatBytesLabel,
  mergeAttachedChecks,
} from "./firewallSchema";

function isStageActive(stage) {
  return Boolean(
    stage.promptInjection.enabled ||
      stage.mcpsec.enabled ||
      stage.pii.enabled ||
      stage.secrets.enabled ||
      stage.attachedChecks.length > 0,
  );
}

// Separates unconfigured state, scanning, flow control, and live policy
// enforcement (P2-C / P2-8).
function getPostureBadge(scanning, argStage, resStage, policy, flowControl) {
  const hasPolicyConfig =
    Boolean(policy.defaultTierEnabled) ||
    (policy.rules || []).length > 0 ||
    (policy.combos || []).length > 0;

  if (!scanning.configured && !flowControl.configured && !hasPolicyConfig) {
    return { tone: "neutral", label: "Not configured" };
  }

  const scanningActive =
    scanning.configured &&
    (scanning.descriptions !== "off" ||
      isStageActive(argStage) ||
      isStageActive(resStage));
  const scanningEnforcing = scanningActive && !scanning.shadow;
  const scanningShadow = scanningActive && scanning.shadow;

  const flowActive = flowControl.configured && flowControl.mode !== "off";
  const flowEnforcing =
    flowControl.configured && flowControl.mode === "enforce";
  const flowShadow = flowControl.configured && flowControl.mode === "shadow";

  const policyEnforcing =
    Boolean(policy.defaultTierEnabled) ||
    (policy.rules || []).some((rule) => !rule.shadow) ||
    (policy.combos || []).length > 0;
  const policyShadow = (policy.rules || []).some((rule) => Boolean(rule.shadow));

  if (!scanningActive && !flowActive && !policyEnforcing && !policyShadow) {
    return { tone: "neutral", label: "Monitoring off" };
  }

  const anyEnforcing = scanningEnforcing || flowEnforcing || policyEnforcing;
  const anyShadow = scanningShadow || flowShadow || policyShadow;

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
  const argStage = deriveStageState(scanning.argumentsTokens);
  const resStage = deriveStageState(scanning.resultsTokens);

  const badge = getPostureBadge(
    scanning,
    argStage,
    resStage,
    policy,
    flowControl,
  );

  const activeShields = [];
  if (scanning.configured) {
    if (
      scanning.descriptions !== "off" ||
      argStage.promptInjection.enabled ||
      resStage.promptInjection.enabled
    ) {
      activeShields.push("Injection");
    }
    if (argStage.mcpsec.enabled || resStage.mcpsec.enabled) {
      activeShields.push("MCPSec");
    }
    if (argStage.pii.enabled || resStage.pii.enabled) {
      activeShields.push("PII");
    }
    if (argStage.secrets.enabled || resStage.secrets.enabled) {
      activeShields.push("Secrets");
    }
  }

  const attachedChecks = mergeAttachedChecks(
    argStage.attachedChecks,
    resStage.attachedChecks,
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

  let shieldsValue = "Not configured";
  if (scanning.configured) {
    shieldsValue =
      activeShields.length > 0
        ? `${activeShields.length} · ${scanningPostureText}`
        : "None";
  }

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
          value={shieldsValue}
          note={
            !scanning.configured
              ? "Configure scanning shields below"
              : activeShields.length > 0
                ? activeShields.join(" · ")
                : "Enable scanning shields below"
          }
        />
        <StatTile
          label="Policy rules"
          value={`${ruleCount} rules · ${comboCount} combos`}
          note={
            policy.defaultTierEnabled
              ? `Destructive prod: ${policy.defaultTier.destructive_prod}`
              : "Default risk tiers: not enforced"
          }
        />
        <StatTile
          label="Taint flow control"
          value={
            flowControl.configured
              ? flowLabelMap[flowControl.mode] || "Shadow"
              : "Not configured"
          }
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
