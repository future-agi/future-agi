import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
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
import {
  deriveStageState,
  findDisabledBuiltinOrgCheck,
  updateStageBuiltinToken,
} from "./firewallSchema";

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

export default function ScanningSection({
  scanning,
  orgChecks,
  disabled,
  onChange,
}) {
  const argStage = deriveStageState(scanning.argumentsTokens);
  const resStage = deriveStageState(scanning.resultsTokens);

  const update = (patch) =>
    onChange({ ...scanning, configured: true, ...patch });

  const updateStageBuiltin = (stageKey, kind, nextSpec) => {
    const tokenKey =
      stageKey === "arguments" ? "argumentsTokens" : "resultsTokens";
    const nextTokens = updateStageBuiltinToken(
      scanning[tokenKey],
      kind,
      nextSpec,
    );
    update({ [tokenKey]: nextTokens });
  };

  const descriptionOptions = DESCRIPTION_MODE_OPTIONS.map((opt) => ({
    ...opt,
    disabled: Boolean(disabled),
  }));

  // P2-2 / P2-G: warn ONLY when an active scanner token in arguments/results
  // exactly matches a disabled org guardrail check's canonical name (wiring_mcp_scan.go:221).
  const activeTokens = [
    ...(scanning.argumentsTokens || []),
    ...(scanning.resultsTokens || []),
  ];
  const disabledInjection = findDisabledBuiltinOrgCheck(
    orgChecks,
    "promptInjection",
    activeTokens,
  );
  const disabledMcpsec = findDisabledBuiltinOrgCheck(
    orgChecks,
    "mcpsec",
    activeTokens,
  );
  const disabledPii = findDisabledBuiltinOrgCheck(
    orgChecks,
    "pii",
    activeTokens,
  );
  const disabledSecrets = findDisabledBuiltinOrgCheck(
    orgChecks,
    "secrets",
    activeTokens,
  );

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
            {!scanning.configured && (
              <Button
                size="small"
                variant="outlined"
                onClick={() => update({})}
                disabled={disabled}
              >
                Enable scanning defaults
              </Button>
            )}
            <GatewayStatusChip
              tone={
                !scanning.configured
                  ? "neutral"
                  : scanning.shadow
                    ? "warning"
                    : "healthy"
              }
              label={
                !scanning.configured
                  ? "Not configured"
                  : scanning.shadow
                    ? "Audit only"
                    : "Enforcing"
              }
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

        {disabledInjection && (
          <Alert severity="warning" sx={{ mb: 2 }}>
            Organization guardrail check &quot;{disabledInjection.name}&quot; is
            disabled — the gateway skips this MCP shield while its org-level
            check is off.
          </Alert>
        )}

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
                checked={argStage.promptInjection.enabled}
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
                checked={resStage.promptInjection.enabled}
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
          {disabledMcpsec && (
            <Alert severity="warning">
              Organization guardrail check &quot;{disabledMcpsec.name}&quot; is
              disabled — the gateway skips MCPSec scanning while its org-level
              check is off.
            </Alert>
          )}
          <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
            <FormControlLabel
              control={
                <AdminSwitch
                  checked={argStage.mcpsec.enabled}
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
                  checked={resStage.mcpsec.enabled}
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
            {disabledPii && (
              <Alert severity="warning" sx={{ mb: 1.5 }}>
                Organization guardrail check &quot;{disabledPii.name}&quot; is
                disabled — the gateway skips PII scanning while its org-level
                check is off.
              </Alert>
            )}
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
                      checked={argStage.pii.enabled}
                      onChange={(e) =>
                        updateStageBuiltin("arguments", "pii", {
                          enabled: e.target.checked,
                          action: argStage.pii.action,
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
                  value={argStage.pii.action}
                  onChange={(e) =>
                    updateStageBuiltin("arguments", "pii", {
                      enabled: true,
                      action: e.target.value,
                    })
                  }
                  disabled={disabled || !argStage.pii.enabled}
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
                      checked={resStage.pii.enabled}
                      onChange={(e) =>
                        updateStageBuiltin("results", "pii", {
                          enabled: e.target.checked,
                          action: resStage.pii.action,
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
                  value={resStage.pii.action}
                  onChange={(e) =>
                    updateStageBuiltin("results", "pii", {
                      enabled: true,
                      action: e.target.value,
                    })
                  }
                  disabled={disabled || !resStage.pii.enabled}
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
            {disabledSecrets && (
              <Alert severity="warning" sx={{ mb: 1.5 }}>
                Organization guardrail check &quot;{disabledSecrets.name}&quot;
                is disabled — the gateway skips secret scanning while its
                org-level check is off.
              </Alert>
            )}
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
                      checked={argStage.secrets.enabled}
                      onChange={(e) =>
                        updateStageBuiltin("arguments", "secrets", {
                          enabled: e.target.checked,
                          action: argStage.secrets.action,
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
                  value={argStage.secrets.action}
                  onChange={(e) =>
                    updateStageBuiltin("arguments", "secrets", {
                      enabled: true,
                      action: e.target.value,
                    })
                  }
                  disabled={disabled || !argStage.secrets.enabled}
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
                      checked={resStage.secrets.enabled}
                      onChange={(e) =>
                        updateStageBuiltin("results", "secrets", {
                          enabled: e.target.checked,
                          action: resStage.secrets.action,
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
                  value={resStage.secrets.action}
                  onChange={(e) =>
                    updateStageBuiltin("results", "secrets", {
                      enabled: true,
                      action: e.target.value,
                    })
                  }
                  disabled={disabled || !resStage.secrets.enabled}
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

ScanningSection.propTypes = {
  scanning: PropTypes.shape({
    configured: PropTypes.bool.isRequired,
    descriptions: PropTypes.oneOf(["off", "warn", "block"]).isRequired,
    shadow: PropTypes.bool.isRequired,
    argumentsTokens: PropTypes.arrayOf(PropTypes.string).isRequired,
    resultsTokens: PropTypes.arrayOf(PropTypes.string).isRequired,
  }).isRequired,
  orgChecks: PropTypes.arrayOf(
    PropTypes.shape({
      name: PropTypes.string.isRequired,
      enabled: PropTypes.bool.isRequired,
    }),
  ),
  disabled: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
};
