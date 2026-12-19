import PropTypes from "prop-types";
import { Icon } from "@iconify/react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  IconButton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import CopyReference from "../CopyReference";
import AdmissionKeyReference from "./AdmissionKeyReference";
import { draftKeyLabeler, listedKeyNames } from "./keyLabels";

const KEY_STATE = {
  idle: "loading",
  loading: "loading",
  ready: "ready",
  error: "error",
};

// Raw ids never show as content (A6): a key reads by its name, an unknown
// key by a count with a Copy reference action for each id.
function warningsFor(report, nameOf) {
  const warnings = report.uncapped.map(({ key, agent }) => ({
    text: `${nameOf(key)} is bound to "${agent}", which has no agent cap in this draft: no agent cap applies to it (its key cap and the per-run ceiling still apply).`,
  }));
  const unknown = report.unknownKeys.length;
  if (unknown)
    warnings.push({
      text:
        unknown === 1
          ? "1 bound key is not an active key of this organization. Check the key: a mistyped key leaves the intended key unbound."
          : `${unknown} bound keys are not active keys of this organization. Check the keys: a mistyped key leaves the intended key unbound.`,
      refs: report.unknownKeys.map((id) => ({ id, label: nameOf(id) })),
    });
  if (report.rolloutConflicts.length)
    warnings.push({
      text: `A routing rollout is configured and its candidate routing does not repeat the binding for ${report.rolloutConflicts.map(nameOf).join(", ")}. The server will refuse this save until the rollout candidate repeats it; this panel never edits a rollout.`,
    });
  return warnings;
}

export default function AdmissionBindingsEditor({
  draft,
  onChange,
  busy,
  report,
  keys,
  keyNameOf,
  onReloadKeys,
}) {
  const bindings = draft.bindings || [];
  const state = KEY_STATE[keys.status] || "loading";
  const activeKeys = keys.keys.filter((key) => key.status === "active");
  const knownIds = new Set(keys.keys.map((key) => key.id));
  const agentIds = draft.agents.map((row) => row.id).filter(Boolean);
  const nameOf =
    keyNameOf ?? draftKeyLabeler(listedKeyNames(keys.keys), [], draft, report);
  const warnings = warningsFor(report, nameOf);
  const setBindings = (next) => onChange({ ...draft, bindings: next });
  const updateRow = (index, field, value) =>
    setBindings(
      bindings.map((row, i) =>
        i === index ? { ...row, [field]: value } : row,
      ),
    );
  // Selecting a key adds its binding; with one agent cap the agent is preset.
  const bindKey = (key) =>
    setBindings([
      ...bindings,
      { key, agent: agentIds.length === 1 ? agentIds[0] : "" },
    ]);
  const names = report.unbound.map((key) => nameOf(key.id)).join(", ");
  return (
    <Stack spacing={1} data-testid="admission-bindings">
      <Typography variant="subtitle2">Key-to-agent bindings</Typography>
      {report.required ? (
        <Alert severity="warning" data-testid="admission-binding-disclosure">
          While any agent cap exists, the gateway refuses requests from every
          execution key that has no binding below, including keys that have no
          cap at all. Bind each key that should keep working; bind a key to an
          agent that has no cap to leave it without an agent cap. Rebinding a
          key moves its future spend to the new agent&apos;s cap; past spend is
          not moved.
        </Alert>
      ) : (
        <Alert severity="info" data-testid="admission-binding-disclosure">
          This draft has no agent cap, so key caps and the per-run ceiling work
          without bindings, and stored bindings are kept. Once an agent cap
          exists, the gateway refuses requests from every execution key without
          a binding.
        </Alert>
      )}
      <Stack direction="row" alignItems="center" gap={1} flexWrap="wrap">
        <Typography
          variant="body2"
          color="text.secondary"
          role="status"
          data-testid="admission-keys-status"
          data-state={state}
        >
          {state === "loading" && "Loading this organization's keys…"}
          {state === "ready" &&
            `${activeKeys.length} active key${activeKeys.length === 1 ? "" : "s"} found in this organization.`}
          {state === "error" &&
            "This organization's keys could not be read, so the keys that would be refused cannot be listed. Add bindings by key ID."}
        </Typography>
        {state !== "loading" && (
          <Button
            variant="outlined"
            size="small"
            onClick={onReloadKeys}
            disabled={busy}
          >
            Reload keys
          </Button>
        )}
      </Stack>
      {bindings.map((row, index) => (
        <Box
          key={index}
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "minmax(0, 1fr) auto",
              sm: "minmax(0, 1fr) minmax(0, 1fr) auto",
            },
            alignItems: "center",
            gap: 1,
          }}
        >
          <Box sx={{ gridColumn: { xs: "1 / -1", sm: "auto" } }}>
            {row.key && !row.manual ? (
              <Box data-testid="admission-binding-key">
                <AdmissionKeyReference
                  label={`Binding ${index + 1} key`}
                  name={nameOf(row.key)}
                  value={row.key}
                  onEdit={() => updateRow(index, "manual", true)}
                />
              </Box>
            ) : (
              <TextField
                size="small"
                fullWidth
                autoFocus={row.manual}
                label={`Binding ${index + 1} key ID`}
                value={row.key}
                helperText={knownIds.has(row.key) ? nameOf(row.key) : undefined}
                onChange={(event) =>
                  updateRow(index, "key", event.target.value)
                }
              />
            )}
          </Box>
          <TextField
            size="small"
            fullWidth
            label={`Binding ${index + 1} agent`}
            value={row.agent}
            onChange={(event) => updateRow(index, "agent", event.target.value)}
          />
          <IconButton
            size="small"
            aria-label={`Remove binding ${index + 1} from draft`}
            sx={{
              alignSelf: "end",
              minInlineSize: { xs: 44, sm: 0 },
              minBlockSize: { xs: 44, sm: 0 },
            }}
            onClick={() => setBindings(bindings.filter((_, i) => i !== index))}
          >
            <Icon icon="solar:trash-bin-trash-linear" width={16} />
          </IconButton>
        </Box>
      ))}
      <Button
        size="small"
        variant="outlined"
        sx={{ alignSelf: "flex-start" }}
        onClick={() =>
          setBindings([...bindings, { key: "", agent: "", manual: true }])
        }
      >
        Add binding
      </Button>
      {report.unbound.length > 0 && (
        <Stack spacing={0.5} data-testid="admission-unbound-keys">
          <Typography variant="subtitle2" color="warning.main">
            Keys that will be refused until they are bound
          </Typography>
          {report.unbound.map((key) => (
            <Stack
              key={key.id}
              direction="row"
              alignItems="center"
              gap={1}
              flexWrap="wrap"
            >
              <Typography variant="body2" sx={{ overflowWrap: "anywhere" }}>
                {nameOf(key.id)}
              </Typography>
              <Button
                variant="outlined"
                size="small"
                aria-label={`Bind ${nameOf(key.id)}`}
                onClick={() => bindKey(key.id)}
              >
                Bind key
              </Button>
              <CopyReference value={key.id} label={nameOf(key.id)} />
            </Stack>
          ))}
        </Stack>
      )}
      {warnings.length > 0 && (
        <Stack spacing={1} data-testid="admission-warnings">
          {warnings.map(({ text, refs }, index) => (
            <Alert key={`${index}:${text}`} severity="warning">
              {text}
              {(refs || []).map(({ id, label }) => (
                <CopyReference key={id} value={id} label={label} />
              ))}
            </Alert>
          ))}
        </Stack>
      )}
      {report.needsAck && (
        <FormControlLabel
          data-testid="admission-unbound-ack"
          control={
            <Checkbox
              checked={draft.ack === report.signature}
              onChange={(event) =>
                onChange({
                  ...draft,
                  ack: event.target.checked ? report.signature : "",
                })
              }
            />
          }
          label={
            report.listUnavailable
              ? "I understand that this organization's key list could not be read, so every key not bound above will be refused once I activate."
              : `I understand that ${report.unbound.length} key${report.unbound.length === 1 ? "" : "s"} without a binding will be refused once I activate: ${names}.`
          }
        />
      )}
    </Stack>
  );
}
AdmissionBindingsEditor.propTypes = {
  draft: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
  busy: PropTypes.bool,
  report: PropTypes.object.isRequired,
  keys: PropTypes.object.isRequired,
  keyNameOf: PropTypes.func,
  onReloadKeys: PropTypes.func.isRequired,
};
