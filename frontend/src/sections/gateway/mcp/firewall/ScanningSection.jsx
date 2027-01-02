import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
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

const DESCRIPTION_MODE_OPTIONS = [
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

  const updateStageBuiltin = (stageKey, builtinKey, patch) => {
    const prevStage = scanning[stageKey];
    update({
      [stageKey]: {
        ...prevStage,
        [builtinKey]: {
          ...prevStage[builtinKey],
          ...patch,
          modified: true,
        },
      },
    });
  };

  const descriptionOptions = DESCRIPTION_MODE_OPTIONS.map((opt) => ({
    ...opt,
    disabled: Boolean(disabled),
  }));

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
        <Box sx={{ mb: 1 }}>
          <SectionTitle title="Prompt injection shield" />
        </Box>
        <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
          Detect direct prompt injection in arguments, indirect injection in
          tool outputs, and poisoned tool descriptions on discovery. Enforcement
          follows Shadow mode above.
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
              onChange={(descriptions) => update({ descriptions })}
              options={descriptionOptions}
            />
          </Stack>

          <Divider />

          <FormControlLabel
            control={
              <AdminSwitch
                checked={scanning.arguments.promptInjection.enabled}
                onChange={(e) =>
                  updateStageBuiltin("arguments", "promptInjection", {
                    enabled: e.target.checked,
                  })
                }
                disabled={disabled}
              />
            }
            label="Scan tool arguments for prompt injection (pre-call)"
          />

          <FormControlLabel
            control={
              <AdminSwitch
                checked={scanning.results.promptInjection.enabled}
                onChange={(e) =>
                  updateStageBuiltin("results", "promptInjection", {
                    enabled: e.target.checked,
                  })
                }
                disabled={disabled}
              />
            }
            label="Scan tool results for indirect prompt injection (post-call)"
          />

          <Divider />

          <Typography
            typography="s1"
            color="text.primary"
            fontWeight="fontWeightMedium"
          >
            Built-in MCPSec regex guard
          </Typography>
          <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
            <FormControlLabel
              control={
                <AdminSwitch
                  checked={scanning.arguments.mcpsec.enabled}
                  onChange={(e) =>
                    updateStageBuiltin("arguments", "mcpsec", {
                      enabled: e.target.checked,
                    })
                  }
                  disabled={disabled}
                />
              }
              label="MCPSec regex guard on arguments"
            />
            <FormControlLabel
              control={
                <AdminSwitch
                  checked={scanning.results.mcpsec.enabled}
                  onChange={(e) =>
                    updateStageBuiltin("results", "mcpsec", {
                      enabled: e.target.checked,
                    })
                  }
                  disabled={disabled}
                />
              }
              label="MCPSec regex guard on results"
            />
          </Stack>
        </Stack>
      </Section>

      <Section variant="panel">
        <Box sx={{ mb: 1 }}>
          <SectionTitle title="PII and secret protection" />
        </Box>
        <Typography typography="s2" color="text.secondary" sx={{ mb: 2 }}>
          Configure blocking or inline remediation independently for inbound
          tool arguments and outbound tool results.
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
            <Typography
              typography="s1"
              color="text.primary"
              fontWeight="fontWeightMedium"
              sx={{ mb: 1.5 }}
            >
              PII detection
            </Typography>
            <Stack spacing={1.5}>
              <Stack
                direction={{ xs: "column", md: "row" }}
                spacing={2}
                alignItems={{ xs: "stretch", md: "center" }}
                justifyContent="space-between"
              >
                <FormControlLabel
                  control={
                    <AdminSwitch
                      checked={scanning.arguments.pii.enabled}
                      onChange={(e) =>
                        updateStageBuiltin("arguments", "pii", {
                          enabled: e.target.checked,
                        })
                      }
                      disabled={disabled}
                    />
                  }
                  label="Enable PII detection (arguments)"
                />
                <TextField
                  select
                  size="small"
                  label="PII action (arguments)"
                  value={scanning.arguments.pii.action}
                  onChange={(e) =>
                    updateStageBuiltin("arguments", "pii", {
                      action: e.target.value,
                    })
                  }
                  disabled={disabled || !scanning.arguments.pii.enabled}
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
                direction={{ xs: "column", md: "row" }}
                spacing={2}
                alignItems={{ xs: "stretch", md: "center" }}
                justifyContent="space-between"
              >
                <FormControlLabel
                  control={
                    <AdminSwitch
                      checked={scanning.results.pii.enabled}
                      onChange={(e) =>
                        updateStageBuiltin("results", "pii", {
                          enabled: e.target.checked,
                        })
                      }
                      disabled={disabled}
                    />
                  }
                  label="Enable PII detection (results)"
                />
                <TextField
                  select
                  size="small"
                  label="PII action (results)"
                  value={scanning.results.pii.action}
                  onChange={(e) =>
                    updateStageBuiltin("results", "pii", {
                      action: e.target.value,
                    })
                  }
                  disabled={disabled || !scanning.results.pii.enabled}
                  sx={{ minWidth: 260 }}
                >
                  {PII_ACTION_OPTIONS.map((opt) => (
                    <MenuItem key={opt.value} value={opt.value}>
                      {opt.label}
                    </MenuItem>
                  ))}
                </TextField>
              </Stack>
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
            <Typography
              typography="s1"
              color="text.primary"
              fontWeight="fontWeightMedium"
              sx={{ mb: 1.5 }}
            >
              Secret protection
            </Typography>
            <Stack spacing={1.5}>
              <Stack
                direction={{ xs: "column", md: "row" }}
                spacing={2}
                alignItems={{ xs: "stretch", md: "center" }}
                justifyContent="space-between"
              >
                <FormControlLabel
                  control={
                    <AdminSwitch
                      checked={scanning.arguments.secrets.enabled}
                      onChange={(e) =>
                        updateStageBuiltin("arguments", "secrets", {
                          enabled: e.target.checked,
                        })
                      }
                      disabled={disabled}
                    />
                  }
                  label="Enable secret redaction (arguments)"
                />
                <TextField
                  select
                  size="small"
                  label="Secret action (arguments)"
                  value={scanning.arguments.secrets.action}
                  onChange={(e) =>
                    updateStageBuiltin("arguments", "secrets", {
                      action: e.target.value,
                    })
                  }
                  disabled={disabled || !scanning.arguments.secrets.enabled}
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
                direction={{ xs: "column", md: "row" }}
                spacing={2}
                alignItems={{ xs: "stretch", md: "center" }}
                justifyContent="space-between"
              >
                <FormControlLabel
                  control={
                    <AdminSwitch
                      checked={scanning.results.secrets.enabled}
                      onChange={(e) =>
                        updateStageBuiltin("results", "secrets", {
                          enabled: e.target.checked,
                        })
                      }
                      disabled={disabled}
                    />
                  }
                  label="Enable secret redaction (results)"
                />
                <TextField
                  select
                  size="small"
                  label="Secret action (results)"
                  value={scanning.results.secrets.action}
                  onChange={(e) =>
                    updateStageBuiltin("results", "secrets", {
                      action: e.target.value,
                    })
                  }
                  disabled={disabled || !scanning.results.secrets.enabled}
                  sx={{ minWidth: 260 }}
                >
                  {SECRET_ACTION_OPTIONS.map((opt) => (
                    <MenuItem key={opt.value} value={opt.value}>
                      {opt.label}
                    </MenuItem>
                  ))}
                </TextField>
              </Stack>
            </Stack>
          </Box>
        </Stack>
      </Section>
    </Stack>
  );
}

const stageShape = PropTypes.shape({
  promptInjection: PropTypes.shape({ enabled: PropTypes.bool.isRequired })
    .isRequired,
  mcpsec: PropTypes.shape({ enabled: PropTypes.bool.isRequired }).isRequired,
  pii: PropTypes.shape({
    enabled: PropTypes.bool.isRequired,
    action: PropTypes.oneOf(["block", "redact", "mask", "hash"]).isRequired,
  }).isRequired,
  secrets: PropTypes.shape({
    enabled: PropTypes.bool.isRequired,
    action: PropTypes.oneOf(["redact", "block"]).isRequired,
  }).isRequired,
  attachedChecks: PropTypes.arrayOf(PropTypes.string).isRequired,
});

ScanningSection.propTypes = {
  scanning: PropTypes.shape({
    descriptions: PropTypes.oneOf(["off", "warn", "block"]).isRequired,
    shadow: PropTypes.bool.isRequired,
    arguments: stageShape.isRequired,
    results: stageShape.isRequired,
  }).isRequired,
  disabled: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
};
