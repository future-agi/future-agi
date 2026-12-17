import PropTypes from "prop-types";
import React, { useEffect, useRef, useState } from "react";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import MenuItem from "@mui/material/MenuItem";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useSearchParams } from "react-router-dom";
import { cloneDeep, set, unset } from "lodash";

import ConfirmDialog from "../components/ConfirmDialog";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { gatewayAdminWhere } from "../constants/gatewayAdmin";
import { useGatewayContext } from "../context/useGatewayContext";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { buildConfigPatch, useConfigPatch } from "../hooks/useConfigPatch";
import { useOrgConfig } from "../providers/hooks/useOrgConfig";
import { SettingsPanel } from "./ui";

// Where an Owner or Admin changes the run guard limit, as the UI path reads.
// The gateway's refusals name the same place (runguard.go raiseMaxCalls).
const RUN_GUARD_PLACE = "Gateway > Settings > Run guard";
const RUN_GUARD_KEY = "routing.agents.envelopes.defaults.max_calls";
const MAX_CALLS_PATH = ["agents", "envelopes", "defaults", "max_calls"];
const ON_BREACH_PATH = ["agents", "envelopes", "on_breach"];
const DEFAULT_ON_BREACH = "stop";

// What the gateway does with a run at its limit (runguard.go).
const ON_BREACH_OPTIONS = [
  {
    value: "stop",
    label: "Stop the run",
    hint: "The next tool call is refused and the run ends.",
    effect:
      "At the limit the run is stopped: its next tool call is refused with agent_envelope_exceeded.",
  },
  {
    value: "pause",
    label: "Pause the run",
    hint: "The next tool call is refused until an Owner or Admin resumes the run.",
    effect:
      "At the limit the run is paused: its next tool call is refused with agent_run_paused until an Owner or Admin resumes it in Gateway > MCP > Tool calls.",
  },
  {
    value: "warn",
    label: "Warn only",
    hint: "Tool calls are still served; the breach is only logged.",
    effect:
      "At the limit tool calls are still served; the breach is only logged.",
  },
  {
    value: "downgrade",
    label: "Downgrade",
    hint: "Tool calls are refused, the same as Stop the run.",
    effect:
      "At the limit the run is downgraded: its next tool call is refused, as with stop.",
  },
];

const optionFor = (value) =>
  ON_BREACH_OPTIONS.find((option) => option.value === value) ||
  ON_BREACH_OPTIONS[0];

function savedOnBreach(routing) {
  const value = routing?.agents?.envelopes?.on_breach;
  return ON_BREACH_OPTIONS.some((option) => option.value === value)
    ? value
    : DEFAULT_ON_BREACH;
}

const RUN_GUARD_INVALID = "Enter a whole number, 0 or more (for example 50).";
const RUN_GUARD_ZERO =
  "At 0, new runs are refused: no agent run can make a tool call.";

// The limit text as a number, or null when it is not a whole number of 0 or
// more.
function parseMaxCalls(text) {
  const value = String(text ?? "").trim();
  if (!/^\d+$/.test(value)) return null;
  const number = Number(value);
  return Number.isSafeInteger(number) ? number : null;
}

function savedMaxCalls(routing) {
  const value = routing?.agents?.envelopes?.defaults?.max_calls;
  return Number.isInteger(value) ? value : null;
}

// A control's container: highlighted when a refusal's deep link names it.
function LimitBox({ testId, highlighted, boxRef, children }) {
  return (
    <Box
      ref={boxRef}
      data-testid={testId}
      data-highlighted={highlighted ? "true" : undefined}
      aria-current={highlighted ? "true" : undefined}
      // The padding sits outside the text column, so the fields line up
      // with the card's title; the highlight border still has room.
      sx={{
        p: 1.5,
        mx: -1.5,
        ...(highlighted
          ? { border: 2, borderColor: "primary.main", borderRadius: 1 }
          : {}),
      }}
    >
      {highlighted && (
        <Chip
          size="small"
          variant="outlined"
          color="primary"
          label="Named in the refusal"
          sx={{ mb: 1 }}
        />
      )}
      {children}
    </Box>
  );
}

LimitBox.propTypes = {
  testId: PropTypes.string.isRequired,
  highlighted: PropTypes.bool,
  boxRef: PropTypes.object,
  children: PropTypes.node,
};

// One agent run's tool-call limit and what the gateway does at it. Saved
// through the org-config update (a merge patch of the routing section), so
// every other routing, agents and envelopes field stays as stored.
export default function RunGuardTab() {
  const { canEdit } = useGatewayAdmin();
  const { gatewayId } = useGatewayContext();
  const { data: config, isLoading, error } = useOrgConfig();
  const save = useConfigPatch({
    action: "Saving the run guard limit",
    successMessage: "Run guard limit saved",
  });
  const [searchParams] = useSearchParams();
  const focus = searchParams.get("limit");
  const maxCallsRef = useRef(null);
  const onBreachRef = useRef(null);
  const routing = config?.routing;
  const stored = savedMaxCalls(routing);
  const storedBreach = savedOnBreach(routing);
  const [draft, setDraft] = useState(stored === null ? "" : String(stored));
  const [breach, setBreach] = useState(storedBreach);
  const [touched, setTouched] = useState(false);
  const [confirmRemove, setConfirmRemove] = useState(false);
  useEffect(() => {
    if (!touched) {
      setDraft(stored === null ? "" : String(stored));
      setBreach(storedBreach);
    }
  }, [stored, storedBreach, touched]);
  const loaded = !isLoading && !error;
  useEffect(() => {
    if (!loaded) return;
    let target = null;
    if (focus === "max_calls") target = maxCallsRef.current;
    if (focus === "on_breach") target = onBreachRef.current;
    if (target && typeof target.scrollIntoView === "function") {
      target.scrollIntoView({ block: "center" });
    }
  }, [focus, loaded]);

  if (isLoading) return <Skeleton variant="rounded" height={160} />;
  if (error) {
    return (
      <Alert severity="error">
        Couldn&apos;t read the run guard limit. Try again in a moment.
      </Alert>
    );
  }

  const parsed = parseMaxCalls(draft);
  const limitChanged = draft.trim() !== (stored === null ? "" : String(stored));
  const breachChanged = breach !== storedBreach;
  const invalid = touched && limitChanged && parsed === null;
  const current =
    stored === null
      ? "No limit is saved in this organization's config."
      : `${stored} tool call${stored === 1 ? "" : "s"} per run.`;
  const effect =
    stored === null
      ? "With no limit saved, a run can make any number of tool calls. The setting below applies once a limit is saved."
      : optionFor(storedBreach).effect;

  const send = (next, onSuccess) => {
    const patch = buildConfigPatch(
      { routing: routing || {} },
      { routing: next },
      ["routing"],
    );
    save.mutate({ gatewayId, patch, saved: config }, { onSuccess });
  };

  const onSave = () => {
    setTouched(true);
    if (limitChanged && parsed === null) return;
    const next = cloneDeep(routing || {});
    if (limitChanged) set(next, MAX_CALLS_PATH, parsed);
    if (breachChanged) set(next, ON_BREACH_PATH, breach);
    send(next, () => setTouched(false));
  };

  const onRemove = () => {
    const next = cloneDeep(routing || {});
    unset(next, MAX_CALLS_PATH);
    send(next, () => {
      setConfirmRemove(false);
      setTouched(false);
      setDraft("");
    });
  };

  return (
    <SettingsPanel
      title="Run guard"
      description={`The most tool calls one agent run may make (${RUN_GUARD_KEY}), and what the gateway does when a run reaches it.`}
      testId="run-guard-panel"
    >
      <Typography typography="s2" color="text.secondary">
        {current}
      </Typography>
      <Typography
        typography="s2"
        color="text.secondary"
        data-testid="run-guard-at-limit"
      >
        {effect}
      </Typography>
      <LimitBox
        testId="run-guard-max-calls"
        highlighted={focus === "max_calls"}
        boxRef={maxCallsRef}
      >
        {canEdit ? (
          <TextField
            label="Tool calls per run"
            size="small"
            value={draft}
            onChange={(event) => {
              setTouched(true);
              setDraft(event.target.value);
            }}
            error={invalid}
            helperText={
              invalid
                ? RUN_GUARD_INVALID
                : parsed === 0
                  ? RUN_GUARD_ZERO
                  : "A whole number, 0 or more."
            }
            inputProps={{ inputMode: "numeric" }}
            sx={{ width: 420, maxWidth: "100%" }}
          />
        ) : (
          <>
            <Typography typography="s2">Tool calls per run</Typography>
            <Typography typography="s2" color="text.secondary">
              {stored === null ? "No limit" : stored}
            </Typography>
            {stored === 0 && (
              <Typography typography="s2">{RUN_GUARD_ZERO}</Typography>
            )}
          </>
        )}
      </LimitBox>
      <LimitBox
        testId="run-guard-on-breach"
        highlighted={focus === "on_breach"}
        boxRef={onBreachRef}
      >
        {canEdit ? (
          <TextField
            select
            label="At the limit"
            size="small"
            value={breach}
            onChange={(event) => {
              setTouched(true);
              setBreach(event.target.value);
            }}
            helperText={optionFor(breach).hint}
            SelectProps={{ renderValue: (value) => optionFor(value).label }}
            sx={{ width: 420, maxWidth: "100%" }}
          >
            {ON_BREACH_OPTIONS.map((option) => (
              <MenuItem key={option.value} value={option.value}>
                <Stack>
                  <Typography typography="s2">{option.label}</Typography>
                  <Typography typography="s3" color="text.secondary">
                    {option.hint}
                  </Typography>
                </Stack>
              </MenuItem>
            ))}
          </TextField>
        ) : (
          <>
            <Typography typography="s2">At the limit</Typography>
            <Typography
              typography="s2"
              color="text.secondary"
              data-testid="run-guard-on-breach-value"
            >
              {optionFor(storedBreach).label}
            </Typography>
          </>
        )}
      </LimitBox>
      {canEdit ? (
        <Stack direction="row" spacing={1}>
          <GatewayAdminOnly allowed={canEdit}>
            <Button
              variant="contained"
              color="primary"
              onClick={onSave}
              disabled={save.isPending || (!limitChanged && !breachChanged)}
            >
              {save.isPending ? "Saving…" : "Save limit"}
            </Button>
          </GatewayAdminOnly>
          {stored !== null && (
            <Button
              variant="outlined"
              color="error"
              onClick={() => setConfirmRemove(true)}
              disabled={save.isPending}
            >
              Remove limit
            </Button>
          )}
        </Stack>
      ) : (
        <Typography typography="s2" color="text.secondary">
          {gatewayAdminWhere(
            "change the run guard limit",
            `in ${RUN_GUARD_PLACE}`,
          )}
        </Typography>
      )}
      <ConfirmDialog
        open={confirmRemove && canEdit}
        onClose={() => setConfirmRemove(false)}
        onConfirm={onRemove}
        isLoading={confirmRemove && save.isPending}
        title="Remove the run guard limit?"
        message="Agent runs will no longer be limited in how many tool calls they can make. Other envelope settings stay as they are."
        confirmLabel="Remove limit"
      />
    </SettingsPanel>
  );
}
