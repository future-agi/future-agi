import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import Section from "src/components/section";

import SegmentedFilter from "../../components/SegmentedFilter";
import { GatewayStatusChip } from "../../components/frame";
import SectionTitle from "../components/SectionTitle";

const FLOW_MODE_OPTIONS = [
  { value: "off", label: "Off" },
  { value: "shadow", label: "Shadow" },
  { value: "enforce", label: "Enforce" },
];

const EGRESS_ACTION_OPTIONS = [
  { value: "approve", label: "Require approval" },
  { value: "deny", label: "Deny" },
];

function flowBehaviorNote(configured, mode, onEgressAfterTaint) {
  if (!configured) {
    return "Flow control is not configured yet. Enable defaults or choose a mode to persist taint tracking for this organization.";
  }
  if (mode === "off") {
    return "Taint tracking is disabled. Outbound writes are governed only by policy rules and risk tiers.";
  }
  const verb =
    onEgressAfterTaint === "deny"
      ? "denied automatically"
      : "paused for human approval";
  if (mode === "shadow") {
    return `Runs reading untrusted external content are marked tainted; subsequent outbound writes are audited in logs (would be ${verb} in enforce mode).`;
  }
  return `Once a run reads untrusted external data or triggers a scan finding, subsequent outbound writes and egress calls are ${verb}.`;
}

export default function FlowControlSection({
  flowControl,
  disabled,
  onChange,
}) {
  const modeOptions = FLOW_MODE_OPTIONS.map((opt) => ({
    ...opt,
    disabled: Boolean(disabled),
  }));
  const egressOptions = EGRESS_ACTION_OPTIONS.map((opt) => ({
    ...opt,
    disabled: Boolean(disabled || flowControl.mode === "off"),
  }));

  const update = (patch) =>
    onChange({ ...flowControl, configured: true, ...patch });

  return (
    <Section variant="panel">
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "center" }}
        justifyContent="space-between"
        spacing={1}
        sx={{ mb: 1 }}
      >
        <SectionTitle title="Flow control (taint tracking)" />
        <Stack direction="row" spacing={1} alignItems="center">
          {!flowControl.configured && (
            <Button
              size="small"
              variant="outlined"
              onClick={() => update({})}
              disabled={disabled}
            >
              Enable flow defaults
            </Button>
          )}
          <GatewayStatusChip
            tone={
              !flowControl.configured || flowControl.mode === "off"
                ? "neutral"
                : flowControl.mode === "enforce"
                  ? "healthy"
                  : "warning"
            }
            label={
              !flowControl.configured
                ? "Not configured"
                : flowControl.mode === "off"
                  ? "Off"
                  : flowControl.mode === "enforce"
                    ? "Enforcing"
                    : "Shadow"
            }
          />
        </Stack>
      </Stack>
      <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
        Prevent prompt-injected exfiltration by tracking when a run ingests
        untrusted external data and gating subsequent outbound writes.
      </Typography>

      <Stack spacing={2}>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ xs: "flex-start", sm: "center" }}
          justifyContent="space-between"
          spacing={1}
        >
          <Box>
            <Typography typography="s1" color="text.primary">
              Taint tracking mode
            </Typography>
            <Typography typography="s2" color="text.secondary">
              Choose whether taint violations are off, audited in shadow mode,
              or enforced live.
            </Typography>
          </Box>
          <SegmentedFilter
            aria-label="Flow control mode"
            value={flowControl.mode}
            onChange={(mode) => update({ mode })}
            options={modeOptions}
          />
        </Stack>

        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ xs: "flex-start", sm: "center" }}
          justifyContent="space-between"
          spacing={1}
        >
          <Box>
            <Typography typography="s1" color="text.primary">
              On egress after taint
            </Typography>
            <Typography typography="s2" color="text.secondary">
              Action taken when a tainted run attempts an outbound write or
              network egress call.
            </Typography>
          </Box>
          <SegmentedFilter
            aria-label="On egress after taint"
            value={flowControl.onEgressAfterTaint}
            onChange={(onEgressAfterTaint) => update({ onEgressAfterTaint })}
            options={egressOptions}
          />
        </Stack>

        <Box
          sx={{
            px: 1.5,
            py: 1,
            borderRadius: 1,
            bgcolor: "action.hover",
          }}
        >
          <Typography typography="s2" color="text.secondary">
            {flowBehaviorNote(
              flowControl.configured,
              flowControl.mode,
              flowControl.onEgressAfterTaint,
            )}
          </Typography>
        </Box>
      </Stack>
    </Section>
  );
}

FlowControlSection.propTypes = {
  flowControl: PropTypes.shape({
    configured: PropTypes.bool.isRequired,
    mode: PropTypes.oneOf(["off", "shadow", "enforce"]).isRequired,
    onEgressAfterTaint: PropTypes.oneOf(["approve", "deny"]).isRequired,
  }).isRequired,
  disabled: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
};
