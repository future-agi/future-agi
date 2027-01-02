import { useConfirmRemoval } from "../hooks/useConfirmRemoval";
/* eslint-disable react/prop-types */
import React from "react";
import {
  Box,
  Stack,
  Typography,
  TextField,
  Switch,
  FormControlLabel,
  Checkbox,
  FormControl,
  FormGroup,
  FormLabel,
  MenuItem,
  Chip,
  IconButton,
  Button,
} from "@mui/material";
import { Icon } from "@iconify/react";
import { atFieldSx, fieldRowSx } from "../components/frame/fieldRow";
import {
  ALERT_CHANNEL_TYPE_OPTIONS,
  ALERT_METRIC_OPTIONS,
  ALERT_SEVERITY_OPTIONS,
  DEFAULT_ALERT_COOLDOWN,
  DEFAULT_ALERT_METRIC,
  DEFAULT_ALERT_SEVERITY,
  DEFAULT_ALERT_WINDOW,
  GATEWAY_EMPTY_ALERT_WINDOW,
  effectiveAlertSeverity,
  isAlertDuration,
} from "../constants/alerting";
import SecretField, { isMaskedSecret } from "../components/SecretField";
import {
  extractAlertRules,
  extractChannels,
} from "../monitoring/alertingModel";
import { useTyped } from "./typedEntries";
import {
  channelNameProblem,
  invalidSecureAlertUrl,
  lacksUrl,
} from "./valueProblems";
import { replayBlockProps } from "src/utils/replay-block";

// The API can also return a bare sentinel. Keep it in the draft until the
// user types a replacement, and never put the sentinel in an editable input.
const secretProps = (value) =>
  value === "__encrypted__"
    ? { value: "", placeholder: "Saved value kept" }
    : { value };

const CONDITIONS = [
  { value: ">=", label: ">=" },
  { value: ">", label: ">" },
  { value: "<=", label: "<=" },
  { value: "<", label: "<" },
  { value: "==", label: "==" },
];

// A stored duration the gateway cannot read (it falls back to its default).
const durationInvalid = (value) =>
  typeof value === "string" && value.trim() !== "" && !isAlertDuration(value);

const AlertingConfigTab = ({
  alerting,
  onChange,
  // What is typed and not added yet (typedEntries.js), kept by the editor.
  typed: editorTyped = undefined,
  onTypedChange = undefined,
}) => {
  const [requestRemoval, confirmation] = useConfirmRemoval("Save and activate");
  const config = alerting || {};
  const rules = extractAlertRules({ alerting: config }).filter(Boolean);
  const channels = extractChannels({ alerting: config }).filter(Boolean);

  const [typed, type] = useTyped(editorTyped, onTypedChange);
  const newChannelName = typed.channel ?? "";
  const nameProblem = channelNameProblem(config, newChannelName);

  const update = (key, value) => {
    onChange({ ...config, [key]: value });
  };

  // Rule handlers
  const handleAddRule = () => {
    update("rules", [
      ...rules,
      {
        name: `rule_${rules.length + 1}`,
        metric: DEFAULT_ALERT_METRIC,
        condition: ">=",
        threshold: 10,
        window: DEFAULT_ALERT_WINDOW,
        cooldown: DEFAULT_ALERT_COOLDOWN,
        severity: DEFAULT_ALERT_SEVERITY,
        channels: [],
      },
    ]);
  };

  const handleRuleChange = (idx, field, value) => {
    const updated = [...rules];
    updated[idx] = { ...updated[idx], [field]: value };
    update("rules", updated);
  };

  const handleRemoveRule = (idx) => {
    requestRemoval(`Alert rule ${rules[idx]?.name || idx + 1}`, () => {
      const updated = [...rules];
      updated.splice(idx, 1);
      update("rules", updated);
    });
  };

  const handleToggleRuleChannel = (ruleIdx, channelName) => {
    const rule = rules[ruleIdx];
    const ruleChannels = rule.channels || [];
    const updated = ruleChannels.includes(channelName)
      ? ruleChannels.filter((c) => c !== channelName)
      : [...ruleChannels, channelName];
    handleRuleChange(ruleIdx, "channels", updated);
  };

  // Channel handlers
  const handleAddChannel = () => {
    if (!newChannelName.trim() || nameProblem) return;
    update("channels", [
      ...channels,
      { name: newChannelName.trim(), type: "webhook", url: "" },
    ]);
    type({ channel: "" });
  };

  const handleChannelChange = (idx, field, value) => {
    const updated = [...channels];
    updated[idx] = { ...updated[idx], [field]: value };
    update("channels", updated);
  };

  const handleRemoveChannel = (idx) => {
    requestRemoval(`Alert channel ${channels[idx]?.name || idx + 1}`, () => {
      const updated = [...channels];
      updated.splice(idx, 1);
      update("channels", updated);
    });
  };

  return (
    <Box>
      {confirmation}
      <Typography variant="m3" component="h3" sx={{ mb: 1 }}>
        Alerting
      </Typography>

      <Typography
        variant="s1"
        color="text.secondary"
        component="p"
        sx={{ mb: 2 }}
      >
        A rule fires when its metric over the window meets the condition, sends
        its severity to each channel, then waits its cooldown (default{" "}
        {DEFAULT_ALERT_COOLDOWN}) before it can fire again.
      </Typography>

      <FormControlLabel
        control={
          <Switch
            checked={config.enabled || false}
            onChange={(e) => update("enabled", e.target.checked)}
          />
        }
        label="Enable per-org alerting"
        sx={{ mb: 2 }}
      />

      {config.enabled && (
        <Stack spacing={3}>
          {/* ===== CHANNELS ===== */}
          <Box>
            <Typography variant="m3" component="h4" sx={{ mb: 1 }}>
              Notification channels
            </Typography>

            {channels.length === 0 && (
              <Typography variant="s1" color="text.secondary" sx={{ mb: 2 }}>
                No channels configured. Add webhook, Slack, Microsoft Teams,
                Google Chat, or PagerDuty channels to receive alerts.
              </Typography>
            )}

            {channels.map((ch, idx) => (
              <Box
                key={idx}
                sx={{ py: 1.5, borderTop: "1px solid", borderColor: "divider" }}
              >
                {/* A stored URL shows helper text below its field, so the
                    row is top-aligned and the chip and remove button sit
                    level with the fields' boxes. */}
                <Stack
                  direction="row"
                  spacing={1.5}
                  alignItems="flex-start"
                  flexWrap="wrap"
                  useFlexGap
                >
                  <Box sx={atFieldSx}>
                    <Chip label={ch.name} size="small" variant="outlined" />
                  </Box>
                  <TextField
                    select
                    size="small"
                    label="Type"
                    value={ch.type || "webhook"}
                    onChange={(e) =>
                      handleChannelChange(idx, "type", e.target.value)
                    }
                    sx={{ width: 130 }}
                  >
                    {ALERT_CHANNEL_TYPE_OPTIONS.map((ct) => (
                      <MenuItem key={ct.value} value={ct.value}>
                        {ct.label}
                      </MenuItem>
                    ))}
                  </TextField>
                  {[
                    "webhook",
                    "slack",
                    "teams",
                    "google_chat",
                    "pagerduty",
                  ].includes(ch.type) &&
                    (isMaskedSecret(ch.url) ? (
                      // A URL that carries a credential (a provider webhook or
                      // token in its path or query) is stored
                      // write-only and reads back as a mask: dots with
                      // Replace, never the mask as a value. Leaving it keeps
                      // the stored URL; a blank after Replace does not.
                      <SecretField
                        label="URL"
                        value={ch.url}
                        onChange={(value) =>
                          handleChannelChange(idx, "url", value)
                        }
                        removable={false}
                        helperText={
                          "Stored and never shown. Replace to change it, or " +
                          "leave it to keep."
                        }
                        sx={{ flex: 1, minWidth: 250 }}
                      />
                    ) : (
                      <TextField
                        {...replayBlockProps()}
                        size="small"
                        label="URL"
                        value={ch.url || ""}
                        error={lacksUrl(ch) || invalidSecureAlertUrl(ch)}
                        helperText={
                          lacksUrl(ch)
                            ? "Without a URL its alerts go nowhere"
                            : invalidSecureAlertUrl(ch)
                              ? "This channel requires an https URL."
                              : undefined
                        }
                        onChange={(e) =>
                          handleChannelChange(idx, "url", e.target.value)
                        }
                        sx={{ flex: 1, minWidth: 250 }}
                        placeholder={
                          ch.type === "slack"
                            ? "https://hooks.slack.com/..."
                            : "https://..."
                        }
                      />
                    ))}
                  {ch.type === "webhook" && (
                    <SecretField
                      label="Signing secret"
                      {...secretProps(ch.signing_secret ?? ch.signingSecret)}
                      onChange={(value) =>
                        handleChannelChange(
                          idx,
                          "signingSecret" in ch
                            ? "signingSecret"
                            : "signing_secret",
                          value,
                        )
                      }
                      helperText="Used for X-Signature-256 request signing."
                      sx={{ flex: 1, minWidth: 250 }}
                    />
                  )}
                  {ch.type === "pagerduty" && (
                    <SecretField
                      label="PagerDuty routing key"
                      {...secretProps(ch.routing_key ?? ch.routingKey)}
                      onChange={(value) =>
                        handleChannelChange(
                          idx,
                          "routingKey" in ch ? "routingKey" : "routing_key",
                          value,
                        )
                      }
                      removable={false}
                      helperText="Required to deliver PagerDuty events."
                      sx={{ flex: 1, minWidth: 250 }}
                    />
                  )}
                  <Box sx={atFieldSx}>
                    <IconButton
                      size="small"
                      aria-label={`Remove alert channel ${ch.name || idx + 1}`}
                      onClick={() => handleRemoveChannel(idx)}
                    >
                      <Icon icon="solar:trash-bin-trash-linear" width={16} />
                    </IconButton>
                  </Box>
                </Stack>
              </Box>
            ))}

            <Stack
              direction="row"
              spacing={1}
              alignItems="center"
              sx={{ ...fieldRowSx, mt: 1 }}
            >
              <TextField
                size="small"
                label="Channel name"
                value={newChannelName}
                error={Boolean(nameProblem)}
                helperText={nameProblem}
                onChange={(e) => type({ channel: e.target.value })}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    handleAddChannel();
                  }
                }}
                sx={{ width: 200 }}
              />
              <Button
                size="small"
                variant="outlined"
                onClick={handleAddChannel}
              >
                Add channel
              </Button>
            </Stack>
          </Box>

          {/* ===== RULES ===== */}
          <Box>
            <Stack
              direction="row"
              justifyContent="space-between"
              alignItems="center"
              sx={{ mb: 2 }}
            >
              <Typography variant="m3" component="h4">
                Alert rules
              </Typography>
              <Button
                size="small"
                variant="outlined"
                onClick={handleAddRule}
                startIcon={<Icon icon="solar:add-linear" width={14} />}
              >
                Add rule
              </Button>
            </Stack>

            {rules.length === 0 && (
              <Typography variant="s1" color="text.secondary">
                No alert rules defined. Add rules to trigger alerts based on
                metrics.
              </Typography>
            )}

            {rules.map((rule, idx) => (
              <Box
                key={idx}
                data-testid="alert-rule-row"
                sx={{ py: 1.5, borderTop: "1px solid", borderColor: "divider" }}
              >
                <Stack spacing={1.5}>
                  {/* Window and Cooldown show helper text below, so the row
                      is top-aligned and the remove button sits level with
                      the boxes. */}
                  <Stack
                    direction="row"
                    spacing={1.5}
                    alignItems="flex-start"
                    flexWrap="wrap"
                    useFlexGap
                  >
                    <TextField
                      size="small"
                      label="Rule name"
                      value={rule.name || ""}
                      onChange={(e) =>
                        handleRuleChange(idx, "name", e.target.value)
                      }
                      sx={{ width: 180 }}
                    />
                    <TextField
                      select
                      size="small"
                      label="Metric"
                      value={rule.metric || DEFAULT_ALERT_METRIC}
                      onChange={(e) =>
                        handleRuleChange(idx, "metric", e.target.value)
                      }
                      sx={{ width: 160 }}
                    >
                      {ALERT_METRIC_OPTIONS.map((m) => (
                        <MenuItem key={m.value} value={m.value}>
                          {m.label}
                        </MenuItem>
                      ))}
                    </TextField>
                    <TextField
                      select
                      size="small"
                      label="Condition"
                      value={rule.condition || ">="}
                      onChange={(e) =>
                        handleRuleChange(idx, "condition", e.target.value)
                      }
                      sx={{ width: 90 }}
                    >
                      {CONDITIONS.map((c) => (
                        <MenuItem key={c.value} value={c.value}>
                          {c.label}
                        </MenuItem>
                      ))}
                    </TextField>
                    <TextField
                      size="small"
                      type="number"
                      label="Threshold"
                      inputProps={{ min: 0 }}
                      error={
                        rule.threshold != null &&
                        (!Number.isFinite(rule.threshold) || rule.threshold < 0)
                      }
                      helperText={
                        rule.threshold != null &&
                        (!Number.isFinite(rule.threshold) || rule.threshold < 0)
                          ? "Enter an alert threshold of 0 or more."
                          : undefined
                      }
                      value={rule.threshold ?? ""}
                      onChange={(e) =>
                        handleRuleChange(
                          idx,
                          "threshold",
                          Number(e.target.value),
                        )
                      }
                      sx={{ width: 110 }}
                    />
                    <TextField
                      size="small"
                      label="Window"
                      value={rule.window ?? ""}
                      onChange={(e) =>
                        handleRuleChange(idx, "window", e.target.value)
                      }
                      placeholder={GATEWAY_EMPTY_ALERT_WINDOW}
                      // Width on the box, so the helper runs its full length.
                      sx={{ "& .MuiInputBase-root": { width: 120 } }}
                      error={durationInvalid(rule.window)}
                      helperText={
                        durationInvalid(rule.window)
                          ? "Not a duration"
                          : `e.g. 5m (empty: ${GATEWAY_EMPTY_ALERT_WINDOW})`
                      }
                    />
                    <TextField
                      size="small"
                      label="Cooldown"
                      value={rule.cooldown ?? ""}
                      onChange={(e) =>
                        handleRuleChange(idx, "cooldown", e.target.value)
                      }
                      placeholder={DEFAULT_ALERT_COOLDOWN}
                      sx={{ "& .MuiInputBase-root": { width: 130 } }}
                      error={durationInvalid(rule.cooldown)}
                      helperText={
                        durationInvalid(rule.cooldown)
                          ? `Not a duration: the gateway uses ${DEFAULT_ALERT_COOLDOWN}`
                          : `e.g. 1h (empty: ${DEFAULT_ALERT_COOLDOWN})`
                      }
                    />
                    <TextField
                      select
                      size="small"
                      label="Severity"
                      value={effectiveAlertSeverity(rule.severity)}
                      onChange={(e) =>
                        handleRuleChange(idx, "severity", e.target.value)
                      }
                      sx={{ width: 120 }}
                    >
                      {ALERT_SEVERITY_OPTIONS.map((sv) => (
                        <MenuItem key={sv.value} value={sv.value}>
                          {sv.label}
                        </MenuItem>
                      ))}
                    </TextField>
                    <Box sx={atFieldSx}>
                      <IconButton
                        size="small"
                        aria-label={`Remove alert rule ${rule.name || idx + 1}`}
                        onClick={() => handleRemoveRule(idx)}
                      >
                        <Icon icon="solar:trash-bin-trash-linear" width={16} />
                      </IconButton>
                    </Box>
                  </Stack>

                  {channels.length > 0 && (
                    <FormControl component="fieldset" variant="standard">
                      <FormLabel component="legend">
                        <Typography variant="label_md" color="text.primary">
                          Notify
                        </Typography>
                      </FormLabel>
                      <FormGroup row>
                        {channels.map((ch) => (
                          <FormControlLabel
                            key={ch.name}
                            control={
                              <Checkbox
                                size="small"
                                checked={(rule.channels || []).includes(
                                  ch.name,
                                )}
                                onChange={() =>
                                  handleToggleRuleChannel(idx, ch.name)
                                }
                              />
                            }
                            label={
                              <Typography variant="s1">{ch.name}</Typography>
                            }
                          />
                        ))}
                      </FormGroup>
                    </FormControl>
                  )}
                </Stack>
              </Box>
            ))}
          </Box>
        </Stack>
      )}
    </Box>
  );
};

export default AlertingConfigTab;
