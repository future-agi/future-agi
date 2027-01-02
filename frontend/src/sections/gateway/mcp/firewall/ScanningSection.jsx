import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Checkbox from "@mui/material/Checkbox";
import Divider from "@mui/material/Divider";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import Section from "src/components/section";

import SegmentedFilter from "../../components/SegmentedFilter";
import { AdminSwitch } from "../../components/GatewayWriteControls";
import { GatewayStatusChip } from "../../components/frame";
import SectionTitle from "../components/SectionTitle";

const MODE_OPTIONS = [
  { value: "off", label: "Off" },
  { value: "warn", label: "Warn" },
  { value: "block", label: "Block" },
];

const PII_ACTION_OPTIONS = [
  { value: "block", label: "Block — refuse call or result" },
  { value: "redact", label: "Redact — strip PII inline" },
  { value: "mask", label: "Mask — obfuscate PII inline" },
  { value: "hash", label: "Hash — deterministic [SHA] token" },
];

const SECRET_ACTION_OPTIONS = [
  { value: "redact", label: "Redact — strip keys & tokens inline" },
  { value: "block", label: "Block — refuse call or result" },
];

export default function ScanningSection({ scanning, disabled, onChange }) {
  const update = (patch) => onChange({ ...scanning, ...patch });

  const handleInjectionModeChange = (nextMode) => {
    if (nextMode === "off") {
      update({
        promptInjectionMode: "off",
        descriptions: "off",
        scanArguments: false,
        scanResults: false,
      });
      return;
    }
    const enableSurfaces = !scanning.scanArguments && !scanning.scanResults;
    update({
      promptInjectionMode: nextMode,
      descriptions: nextMode,
      scanArguments: enableSurfaces ? true : scanning.scanArguments,
      scanResults: enableSurfaces ? true : scanning.scanResults,
    });
  };

  const handlePiiToggle = (checked) => {
    update({
      pii: {
        ...scanning.pii,
        enabled: checked,
        arguments:
          checked && !scanning.pii.arguments && !scanning.pii.results
            ? true
            : scanning.pii.arguments,
        results:
          checked && !scanning.pii.arguments && !scanning.pii.results
            ? true
            : scanning.pii.results,
      },
    });
  };

  const handlePiiScope = (field, checked) => {
    const next = { ...scanning.pii, [field]: checked };
    if (!next.arguments && !next.results) {
      next.enabled = false;
    }
    update({ pii: next });
  };

  const handleSecretToggle = (checked) => {
    update({
      secrets: {
        ...scanning.secrets,
        enabled: checked,
        arguments:
          checked && !scanning.secrets.arguments && !scanning.secrets.results
            ? true
            : scanning.secrets.arguments,
        results:
          checked && !scanning.secrets.arguments && !scanning.secrets.results
            ? true
            : scanning.secrets.results,
      },
    });
  };

  const handleSecretScope = (field, checked) => {
    const next = { ...scanning.secrets, [field]: checked };
    if (!next.arguments && !next.results) {
      next.enabled = false;
    }
    update({ secrets: next });
  };

  const disableOptions = (opts) =>
    opts.map((opt) => ({ ...opt, disabled: Boolean(disabled) }));

  return (
    <Stack spacing={3}>
      <Section variant="panel">
        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ xs: "flex-start", sm: "center" }}
          justifyContent="space-between"
          spacing={1.5}
        >
          <Box>
            <SectionTitle title="Shadow mode" />
            <Typography typography="s2" color="text.secondary" sx={{ mt: 0.5 }}>
              Evaluate firewall scanners and record verdicts in tool-call logs
              and SIEM without blocking live tool calls.
            </Typography>
          </Box>
          <Stack direction="row" spacing={1.5} alignItems="center">
            <GatewayStatusChip
              tone={scanning.shadow ? "warning" : "healthy"}
              label={scanning.shadow ? "Audit only" : "Enforcing"}
            />
            <FormControlLabel
              control={
                <AdminSwitch
                  checked={scanning.shadow}
                  onChange={(e) => update({ shadow: e.target.checked })}
                  disabled={disabled}
                />
              }
              label="Shadow mode"
              sx={{ mr: 0 }}
            />
          </Stack>
        </Stack>
      </Section>

      <Section variant="panel">
        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ xs: "flex-start", sm: "center" }}
          justifyContent="space-between"
          spacing={1.5}
          sx={{ mb: 1.5 }}
        >
          <Box>
            <SectionTitle title="Prompt injection shield" />
            <Typography typography="s2" color="text.secondary" sx={{ mt: 0.5 }}>
              Detect direct prompt injection in arguments, indirect injection in
              tool outputs, and poisoned tool descriptions on discovery.
            </Typography>
          </Box>
          <SegmentedFilter
            aria-label="Prompt injection shield mode"
            value={scanning.promptInjectionMode}
            onChange={handleInjectionModeChange}
            options={disableOptions(MODE_OPTIONS)}
          />
        </Stack>

        <Divider sx={{ my: 2 }} />

        <Stack spacing={2}>
          <Stack
            direction={{ xs: "column", sm: "row" }}
            alignItems={{ xs: "flex-start", sm: "center" }}
            justifyContent="space-between"
            spacing={1}
          >
            <Box>
              <Typography typography="s1" color="text.primary">
                Tool descriptions (tools/list)
              </Typography>
              <Typography typography="s2" color="text.secondary">
                Warn on or drop upstream tools whose descriptions hide
                prompt-injection instructions.
              </Typography>
            </Box>
            <SegmentedFilter
              aria-label="Tool description scanning mode"
              value={scanning.descriptions}
              onChange={(descriptions) => {
                const allOff =
                  descriptions === "off" &&
                  !scanning.scanArguments &&
                  !scanning.scanResults;
                update({
                  descriptions,
                  promptInjectionMode: allOff
                    ? "off"
                    : descriptions !== "off" &&
                        scanning.promptInjectionMode === "off"
                      ? descriptions
                      : scanning.promptInjectionMode,
                });
              }}
              options={disableOptions(MODE_OPTIONS)}
            />
          </Stack>

          <FormControlLabel
            control={
              <AdminSwitch
                checked={
                  scanning.promptInjectionMode !== "off" &&
                  scanning.scanArguments
                }
                onChange={(e) => {
                  const checked = e.target.checked;
                  const allOff =
                    !checked &&
                    !scanning.scanResults &&
                    scanning.descriptions === "off";
                  update({
                    scanArguments: checked,
                    promptInjectionMode: allOff
                      ? "off"
                      : checked && scanning.promptInjectionMode === "off"
                        ? "block"
                        : scanning.promptInjectionMode,
                  });
                }}
                disabled={disabled}
              />
            }
            label="Scan tool arguments for prompt injection (pre-call)"
          />

          <FormControlLabel
            control={
              <AdminSwitch
                checked={
                  scanning.promptInjectionMode !== "off" && scanning.scanResults
                }
                onChange={(e) => {
                  const checked = e.target.checked;
                  const allOff =
                    !checked &&
                    !scanning.scanArguments &&
                    scanning.descriptions === "off";
                  update({
                    scanResults: checked,
                    promptInjectionMode: allOff
                      ? "off"
                      : checked && scanning.promptInjectionMode === "off"
                        ? "block"
                        : scanning.promptInjectionMode,
                  });
                }}
                disabled={disabled}
              />
            }
            label="Scan tool results for indirect prompt injection (post-call)"
          />
        </Stack>
      </Section>

      <Section variant="panel">
        <Box sx={{ mb: 1 }}>
          <SectionTitle title="PII and secret protection" />
        </Box>
        <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
          Block or remediate sensitive data inline across tool arguments and
          results without hosting an external service.
        </Typography>

        <Stack spacing={2.5}>
          <Box
            sx={{
              p: 1.5,
              borderRadius: 1,
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            <Stack
              direction={{ xs: "column", md: "row" }}
              spacing={2}
              alignItems={{ xs: "stretch", md: "center" }}
              justifyContent="space-between"
            >
              <FormControlLabel
                control={
                  <AdminSwitch
                    checked={scanning.pii.enabled}
                    onChange={(e) => handlePiiToggle(e.target.checked)}
                    disabled={disabled}
                  />
                }
                label="Enable PII detection"
              />
              <TextField
                select
                size="small"
                label="PII action"
                value={scanning.pii.action}
                onChange={(e) =>
                  update({
                    pii: { ...scanning.pii, action: e.target.value },
                  })
                }
                disabled={disabled || !scanning.pii.enabled}
                sx={{ minWidth: 260 }}
              >
                {PII_ACTION_OPTIONS.map((opt) => (
                  <MenuItem key={opt.value} value={opt.value}>
                    {opt.label}
                  </MenuItem>
                ))}
              </TextField>
            </Stack>

            <Stack
              direction={{ xs: "column", sm: "row" }}
              spacing={2}
              sx={{ mt: 1, pl: { sm: 1 } }}
            >
              <FormControlLabel
                control={
                  <Checkbox
                    size="small"
                    checked={scanning.pii.arguments}
                    onChange={(e) =>
                      handlePiiScope("arguments", e.target.checked)
                    }
                    disabled={disabled || !scanning.pii.enabled}
                  />
                }
                label="Apply PII check to tool arguments"
              />
              <FormControlLabel
                control={
                  <Checkbox
                    size="small"
                    checked={scanning.pii.results}
                    onChange={(e) =>
                      handlePiiScope("results", e.target.checked)
                    }
                    disabled={disabled || !scanning.pii.enabled}
                  />
                }
                label="Apply PII check to tool results"
              />
            </Stack>
          </Box>

          <Box
            sx={{
              p: 1.5,
              borderRadius: 1,
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            <Stack
              direction={{ xs: "column", md: "row" }}
              spacing={2}
              alignItems={{ xs: "stretch", md: "center" }}
              justifyContent="space-between"
            >
              <FormControlLabel
                control={
                  <AdminSwitch
                    checked={scanning.secrets.enabled}
                    onChange={(e) => handleSecretToggle(e.target.checked)}
                    disabled={disabled}
                  />
                }
                label="Enable secret redaction"
              />
              <TextField
                select
                size="small"
                label="Secret action"
                value={scanning.secrets.action}
                onChange={(e) =>
                  update({
                    secrets: { ...scanning.secrets, action: e.target.value },
                  })
                }
                disabled={disabled || !scanning.secrets.enabled}
                sx={{ minWidth: 260 }}
              >
                {SECRET_ACTION_OPTIONS.map((opt) => (
                  <MenuItem key={opt.value} value={opt.value}>
                    {opt.label}
                  </MenuItem>
                ))}
              </TextField>
            </Stack>

            <Stack
              direction={{ xs: "column", sm: "row" }}
              spacing={2}
              sx={{ mt: 1, pl: { sm: 1 } }}
            >
              <FormControlLabel
                control={
                  <Checkbox
                    size="small"
                    checked={scanning.secrets.arguments}
                    onChange={(e) =>
                      handleSecretScope("arguments", e.target.checked)
                    }
                    disabled={disabled || !scanning.secrets.enabled}
                  />
                }
                label="Apply secret check to tool arguments"
              />
              <FormControlLabel
                control={
                  <Checkbox
                    size="small"
                    checked={scanning.secrets.results}
                    onChange={(e) =>
                      handleSecretScope("results", e.target.checked)
                    }
                    disabled={disabled || !scanning.secrets.enabled}
                  />
                }
                label="Apply secret check to tool results"
              />
            </Stack>
          </Box>
        </Stack>
      </Section>
    </Stack>
  );
}

ScanningSection.propTypes = {
  scanning: PropTypes.shape({
    descriptions: PropTypes.oneOf(["off", "warn", "block"]).isRequired,
    shadow: PropTypes.bool.isRequired,
    promptInjectionMode: PropTypes.oneOf(["off", "warn", "block"]).isRequired,
    scanArguments: PropTypes.bool.isRequired,
    scanResults: PropTypes.bool.isRequired,
    pii: PropTypes.shape({
      enabled: PropTypes.bool.isRequired,
      action: PropTypes.oneOf(["block", "redact", "mask", "hash"]).isRequired,
      arguments: PropTypes.bool.isRequired,
      results: PropTypes.bool.isRequired,
    }).isRequired,
    secrets: PropTypes.shape({
      enabled: PropTypes.bool.isRequired,
      action: PropTypes.oneOf(["redact", "block"]).isRequired,
      arguments: PropTypes.bool.isRequired,
      results: PropTypes.bool.isRequired,
    }).isRequired,
  }).isRequired,
  disabled: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
};
