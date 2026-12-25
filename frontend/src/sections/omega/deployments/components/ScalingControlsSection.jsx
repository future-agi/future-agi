import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import TextField from "@mui/material/TextField";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import { alpha } from "@mui/material/styles";

import { replicaFilesNote } from "../lib/replicaFiles";
import {
  DEFAULT_UNKNOWN_DEPLOYMENT_PLAN,
  clampReplicaCountToCap,
  defaultScalingFor,
  effectiveReplicaCap,
  isGrandfatheredReplicaCap,
  isUnlimitedReplicaCap,
  normalizeScaling,
  replicaCapOf,
  scalingProblems,
} from "../lib/scalingTracing";
import { noWayBack } from "../lib/lowerMaximum";

function Card({ testId, children }) {
  return (
    <Box
      data-testid={testId}
      sx={{
        p: { xs: 2, sm: 2.5 },
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1.5,
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        gap: 2,
        minWidth: 0,
      }}
    >
      {children}
    </Box>
  );
}

Card.propTypes = { testId: PropTypes.string, children: PropTypes.node };

const Heading = () => (
  <Typography typography="s1" fontWeight={600} color="text.primary">
    Scaling
  </Typography>
);

/** An empty or half typed box stays as typed; `scalingProblems` names it. */
const numberFrom = (raw) => (raw.trim() === "" ? NaN : Number(raw));
const shown = (value) => (Number.isFinite(value) ? value : "");

/** Only the first replica has the threads and sessions of these. */
const FIRST_REPLICA_COPY =
  "Several replicas help new threads and runs of Studio's API (/studio/v1) only. LangGraph clients, A2A, MCP, hooks, channels and your own routes always use the first replica, because it keeps their threads and sessions.";

/** What the person may set as the maximum, and who says so. */
function maxReplicasHint(
  { cap, from },
  { grandfatheredMaxReplicas, isRunning, usualMaxReplicas },
) {
  if (cap === null)
    return `${
      usualMaxReplicas > 0 && !(grandfatheredMaxReplicas > usualMaxReplicas)
        ? `Usually up to ${usualMaxReplicas} for this workspace. `
        : ""
    }The server checks this number when you send it.`;
  if (isUnlimitedReplicaCap(cap))
    return "Unlimited replicas for this workspace";
  const isAbove = isGrandfatheredReplicaCap(cap, grandfatheredMaxReplicas);
  if (from !== "plan") {
    const allows = `${from === "server" ? "This server allows" : "This deployment may have"} up to ${cap}`;
    return isAbove && isRunning
      ? `${allows}. The saved maximum is still ${grandfatheredMaxReplicas}.`
      : allows;
  }
  if (isAbove)
    return `Grandfathered at ${grandfatheredMaxReplicas} replicas (plan cap: ${cap}). You can keep or lower this limit.`;
  return `Up to ${cap} replicas for this workspace`;
}

/**
 * The replica limits of a deployment: in the New deployment form (inline) and
 * in the settings of a running one (with its own Save).
 *
 * `limit` is what the server allows (lib/useDeploymentLimits.js): a number,
 * null when scaling is not set up there, undefined when it does not say;
 * `limitedBy` is whose limit that is, "server" or "plan".
 * `plan` is the workspace's plan, or null when it has none to read. It sets a
 * limit where the server names none. `usualMaxReplicas` only tells the person
 * what the plan has, and the server decides.
 * `savedMinReplicas` is the minimum a running deployment has: with
 * `grandfatheredMaxReplicas` it tells limits that stay as they are from changed
 * ones, which must fit what the server allows.
 * `refusal` is why the server did not take the maximum in the box.
 * `replicaFiles` is what the server says about files (lib/replicaFiles.js).
 * `hostOnly`: without a public address nothing spreads the calls over replicas.
 */
export default function ScalingControlsSection({
  value,
  onChange,
  plan = DEFAULT_UNKNOWN_DEPLOYMENT_PLAN,
  limit = undefined,
  limitedBy = undefined,
  usualMaxReplicas = undefined,
  grandfatheredMaxReplicas = undefined,
  savedMinReplicas = undefined,
  replicaFiles = undefined,
  hostOnly = false,
  problems: externalProblems,
  onSave,
  saving = false,
  dirty = false,
  savedNotice = "",
  refusal = "",
  saveError = "",
  saveConflict = false,
  saveDisabled = false,
  scaleMissing = false,
  onRefresh = undefined,
  disabled = false,
  testId = "scaling-controls-section",
}) {
  const replicaCap = replicaCapOf({ limit, limitedBy, plan });
  if (replicaCap.off)
    return (
      <Card testId={testId}>
        <Box data-testid="scaling-off">
          <Heading />
          <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
            Scaling is not set up on this server. A deployment runs as one
            replica that stays on.
          </Typography>
        </Box>
      </Card>
    );

  const { cap } = replicaCap;
  const current = value || defaultScalingFor(replicaCap);
  const scaling = normalizeScaling(current);
  const highest = effectiveReplicaCap(cap, grandfatheredMaxReplicas);
  const max =
    highest === null || isUnlimitedReplicaCap(highest) ? {} : { max: highest };
  const problems =
    externalProblems ||
    scalingProblems(current, {
      planCap: cap,
      capFrom: replicaCap.from,
      existingMaxReplicas: grandfatheredMaxReplicas,
      existingMinReplicas: savedMinReplicas,
    });
  const isScaleToZero = (current.minReplicas ?? scaling.minReplicas) === 0;
  const maximum = current.maxReplicas ?? scaling.maxReplicas;
  const lowered = maximum >= 1 && maximum < grandfatheredMaxReplicas;
  const filesNote = replicaFilesNote(maximum, replicaFiles);
  const closed = noWayBack(replicaCap, grandfatheredMaxReplicas);

  const update = (patch) => {
    const next = { ...scaling, ...current, ...patch };
    // More replicas always on than may run at most: the maximum goes along.
    if ("minReplicas" in patch && next.minReplicas > next.maxReplicas)
      next.maxReplicas = clampReplicaCountToCap(next.minReplicas, highest);
    onChange(next);
  };

  return (
    <Card testId={testId}>
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          justifyContent: "space-between",
          gap: 1.5,
          flexWrap: "wrap",
        }}
      >
        <Box sx={{ minWidth: 0 }}>
          <Heading />
          <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
            How many copies (replicas) of the project may run. More start when
            it gets busy and stop again when it is quiet.
          </Typography>
        </Box>
        <Chip
          size="small"
          data-testid="scaling-mode-badge"
          label={isScaleToZero ? "Scales to zero" : "Always on"}
          sx={(theme) => ({
            fontWeight: 600,
            fontVariantNumeric: "tabular-nums",
            bgcolor: alpha(
              isScaleToZero
                ? theme.palette.success.main
                : theme.palette.primary.main,
              0.12,
            ),
            color: isScaleToZero ? "success.main" : "primary.main",
          })}
        />
      </Box>

      <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
        <Typography typography="s3" fontWeight={600} color="text.secondary">
          When nobody calls it
        </Typography>
        <Box>
          <ToggleButtonGroup
            exclusive
            size="small"
            value={isScaleToZero ? "zero" : "warm"}
            disabled={disabled}
            aria-label="Minimum replica mode"
            onChange={(_e, next) => {
              if (next === "zero") update({ minReplicas: 0 });
              if (next === "warm") update({ minReplicas: 1 });
            }}
          >
            <ToggleButton value="zero" data-testid="scaling-mode-zero">
              Scale to zero
            </ToggleButton>
            <ToggleButton value="warm" data-testid="scaling-mode-warm">
              Always on
            </ToggleButton>
          </ToggleButtonGroup>
        </Box>
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="scaling-mode-note"
        >
          {isScaleToZero
            ? "It stops after a quiet time. The next call starts it again and waits until it is up."
            : "The minimum keeps running, so a call never waits for a start."}
        </Typography>
      </Box>

      {!hostOnly && (
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="scaling-first-replica-note"
        >
          {FIRST_REPLICA_COPY}
        </Typography>
      )}

      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", sm: "repeat(2, minmax(0, 1fr))" },
          gap: 2,
        }}
      >
        <TextField
          size="small"
          type="number"
          label="Min replicas"
          disabled={disabled}
          value={shown(current.minReplicas ?? scaling.minReplicas)}
          onChange={(e) => update({ minReplicas: numberFrom(e.target.value) })}
          error={Boolean(problems.minReplicas)}
          helperText={
            problems.minReplicas ||
            (isScaleToZero ? "None while nobody calls it" : "Always running")
          }
          inputProps={{
            min: 0,
            ...max,
            step: 1,
            "aria-label": "Min replicas",
            "data-testid": "scaling-min-replicas",
          }}
          sx={{ "& input": { fontVariantNumeric: "tabular-nums" } }}
        />
        <TextField
          size="small"
          type="number"
          label="Max replicas"
          disabled={disabled}
          value={shown(current.maxReplicas ?? scaling.maxReplicas)}
          onChange={(e) => update({ maxReplicas: numberFrom(e.target.value) })}
          error={Boolean(problems.maxReplicas || refusal)}
          helperText={
            problems.maxReplicas ||
            (refusal ? (
              // Said aloud when it comes: the focus is on Save, not in the box.
              <span role="alert">{refusal}</span>
            ) : (
              maxReplicasHint(replicaCap, {
                grandfatheredMaxReplicas,
                isRunning: savedMinReplicas !== undefined,
                usualMaxReplicas,
              })
            ))
          }
          inputProps={{
            min: 1,
            ...max,
            step: 1,
            "aria-label": "Max replicas",
            "data-testid": "scaling-max-replicas",
          }}
          sx={{ "& input": { fontVariantNumeric: "tabular-nums" } }}
        />
      </Box>

      {lowered && (
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="scaling-lower-note"
        >
          Replicas above {maximum} will be switched off. Conversations and runs
          stored on them cannot be opened while they are off.
          {closed ? ` ${closed}.` : ""}
        </Typography>
      )}
      {filesNote && (
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="scaling-own-disk-note"
        >
          {filesNote}
        </Typography>
      )}

      {scaleMissing && (
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="scaling-unavailable-note"
        >
          Current scaling policy was not reported; saving is disabled.
        </Typography>
      )}

      {saveError && (
        <Alert
          severity="error"
          data-testid="scaling-save-error"
          action={
            saveConflict && onRefresh ? (
              <Button
                color="inherit"
                size="small"
                onClick={onRefresh}
                data-testid="scaling-refresh-btn"
              >
                Refresh
              </Button>
            ) : undefined
          }
        >
          {saveError}
        </Alert>
      )}
      {savedNotice && <Alert severity="success">{savedNotice}</Alert>}

      {onSave && (
        <Box sx={{ display: "flex", justifyContent: "flex-end" }}>
          <LoadingButton
            size="small"
            variant="contained"
            loading={saving}
            disabled={
              disabled ||
              saveDisabled ||
              !dirty ||
              Object.keys(problems).length > 0
            }
            onClick={() => onSave(scaling)}
            data-testid="scaling-save-btn"
          >
            Save scaling settings
          </LoadingButton>
        </Box>
      )}
    </Card>
  );
}

ScalingControlsSection.propTypes = {
  value: PropTypes.shape({
    minReplicas: PropTypes.number,
    maxReplicas: PropTypes.number,
  }),
  onChange: PropTypes.func.isRequired,
  plan: PropTypes.string,
  limit: PropTypes.number,
  limitedBy: PropTypes.string,
  usualMaxReplicas: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  grandfatheredMaxReplicas: PropTypes.number,
  savedMinReplicas: PropTypes.number,
  replicaFiles: PropTypes.shape({ note: PropTypes.string }),
  hostOnly: PropTypes.bool,
  problems: PropTypes.object,
  onSave: PropTypes.func,
  saving: PropTypes.bool,
  dirty: PropTypes.bool,
  savedNotice: PropTypes.string,
  refusal: PropTypes.string,
  saveError: PropTypes.string,
  saveConflict: PropTypes.bool,
  saveDisabled: PropTypes.bool,
  scaleMissing: PropTypes.bool,
  onRefresh: PropTypes.func,
  disabled: PropTypes.bool,
  testId: PropTypes.string,
};
