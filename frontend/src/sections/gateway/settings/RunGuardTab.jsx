import PropTypes from "prop-types";
import React, { useEffect, useRef, useState } from "react";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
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
import {
  buildConfigPatch,
  isConfigConflict,
  useConfigPatch,
} from "../hooks/useConfigPatch";
import { useOrgConfig } from "../providers/hooks/useOrgConfig";
import { NamedInRefusalChip, REFUSAL_HIGHLIGHT_SX } from "./RefusalHighlight";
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
      "At the limit the run is paused: its next tool call is refused with agent_run_paused until an Owner or Admin resumes it in Connectors & MCP > Analytics & tool calls > Call log.",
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
      sx={{ p: 1.5, ...(highlighted ? REFUSAL_HIGHLIGHT_SX : {}) }}
    >
      {highlighted && <NamedInRefusalChip sx={{ mb: 1 }} />}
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
  const { data: latest, isLoading, error, refetch } = useOrgConfig();
  const save = useConfigPatch({
    action: "Saving the run guard limit",
    successMessage: "Run guard limit saved",
  });
  const [searchParams] = useSearchParams();
  const focus = searchParams.get("limit");
  const maxCallsRef = useRef(null);
  const onBreachRef = useRef(null);
  // The config an unsaved change was started from. The change is compared with
  // it and saved against it, whatever a newer read holds.
  const [editedFrom, setEditedFrom] = useState(null);
  const config = editedFrom ?? latest ?? {};
  const { routing } = config;
  const stored = savedMaxCalls(routing);
  const storedBreach = savedOnBreach(routing);
  const [draft, setDraft] = useState(stored === null ? "" : String(stored));
  const [breach, setBreach] = useState(storedBreach);
  const touched = editedFrom !== null;
  const [removeFrom, setRemoveFrom] = useState(null);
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
      <Alert
        severity="error"
        action={
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => refetch?.()}
          >
            Try again
          </Button>
        }
      >
        Couldn&apos;t read the run guard limit.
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

  const send = (from, change) => {
    const next = cloneDeep(from.routing || {});
    change(next);
    const patch = buildConfigPatch(
      { routing: from.routing || {} },
      { routing: next },
      ["routing"],
    );
    const close = () => {
      setRemoveFrom(null);
      setEditedFrom(null);
    };
    save.mutate(
      { gatewayId, patch, saved: from },
      {
        onSuccess: close,
        onError: (err) => isConfigConflict(err) && close(),
      },
    );
  };

  const onSave = () => {
    if (limitChanged && parsed === null) return;
    send(config, (next) => {
      if (limitChanged) set(next, MAX_CALLS_PATH, parsed);
      if (breachChanged) set(next, ON_BREACH_PATH, breach);
    });
  };

  const onRemove = () =>
    send(removeFrom, (next) => unset(next, MAX_CALLS_PATH));

  return (
    <SettingsPanel
      title="Run guard"
      description={`The most tool calls one agent run may make (${RUN_GUARD_KEY}), and what the gateway does when a run reaches it.`}
      testId="run-guard-panel"
    >
      <Typography typography="s1" color="text.secondary">
        {current}
      </Typography>
      <Typography
        typography="s1"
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
              setEditedFrom(config);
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
            <Typography typography="s1">Tool calls per run</Typography>
            <Typography typography="s1" color="text.secondary">
              {stored === null ? "No limit" : stored}
            </Typography>
            {stored === 0 && (
              <Typography typography="s1">{RUN_GUARD_ZERO}</Typography>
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
              setEditedFrom(config);
              setBreach(event.target.value);
            }}
            helperText={optionFor(breach).hint}
            SelectProps={{ renderValue: (value) => optionFor(value).label }}
            sx={{ width: 420, maxWidth: "100%" }}
          >
            {ON_BREACH_OPTIONS.map((option) => (
              <MenuItem key={option.value} value={option.value}>
                <Stack>
                  <Typography typography="s1">{option.label}</Typography>
                  <Typography typography="s3" color="text.secondary">
                    {option.hint}
                  </Typography>
                </Stack>
              </MenuItem>
            ))}
          </TextField>
        ) : (
          <>
            <Typography typography="s1">At the limit</Typography>
            <Typography
              typography="s1"
              color="text.secondary"
              data-testid="run-guard-on-breach-value"
            >
              {optionFor(storedBreach).label}
            </Typography>
          </>
        )}
      </LimitBox>
      {canEdit ? (
        <Stack direction="row" spacing={1} sx={{ px: 1.5 }}>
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
              onClick={() => setRemoveFrom(config)}
              disabled={save.isPending}
            >
              Remove limit
            </Button>
          )}
        </Stack>
      ) : (
        <Typography typography="s1" color="text.secondary">
          {gatewayAdminWhere(
            "change the run guard limit",
            `in ${RUN_GUARD_PLACE}`,
          )}
        </Typography>
      )}
      <ConfirmDialog
        open={removeFrom !== null && canEdit}
        onClose={() => setRemoveFrom(null)}
        onConfirm={onRemove}
        isLoading={removeFrom !== null && save.isPending}
        title="Remove the run guard limit?"
        message="Agent runs will no longer be limited in how many tool calls they can make. Other envelope settings stay as they are."
        confirmLabel="Remove limit"
        confirmColor="error"
      />
    </SettingsPanel>
  );
}
