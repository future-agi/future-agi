import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonGroup from "@mui/material/ButtonGroup";
import Chip from "@mui/material/Chip";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import { alpha } from "@mui/material/styles";

import {
  DEFAULT_SCALING,
  IDLE_TIMEOUT_PRESETS,
  PLAN_MAX_REPLICAS,
  capacityRateSummary,
  normalizeScaling,
  scalingProblems,
  warmReplicaEstimateCopy,
} from "../lib/scalingTracing";

const MONO = '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

/**
 * Stripe/Modal-grade Autoscaling & Concurrency control card.
 * Reused in Create Deployment Step 2 (inline) and Deployment Detail Settings (live PATCH).
 */
export default function ScalingControlsSection({
  value,
  onChange,
  plan = "team",
  problems: externalProblems,
  onSave,
  saving = false,
  dirty = false,
  savedNotice = "",
  saveError = "",
  saveConflict = false,
  saveDisabled = false,
  scaleMissing = false,
  onRefresh = undefined,
  disabled = false,
  testId = "scaling-controls-section",
  editableReplicaPolicy = true,
}) {
  const scaling = normalizeScaling(value || DEFAULT_SCALING);
  const planCap = PLAN_MAX_REPLICAS[plan] || PLAN_MAX_REPLICAS.team;
  const problems =
    externalProblems || scalingProblems(scaling, { planCap });
  const isScaleToZero = scaling.minReplicas === 0;
  const hasProblems = Object.keys(problems).length > 0;

  const update = (patch) => {
    const next = { ...scaling, ...patch };
    if (next.minReplicas > next.maxReplicas) {
      next.maxReplicas = Math.min(planCap, next.minReplicas);
    }
    onChange(next);
  };

  const setNumeric = (field, raw) => {
    const parsed = Number.parseInt(raw, 10);
    if (Number.isNaN(parsed)) {
      update({ [field]: 0 });
      return;
    }
    update({ [field]: parsed });
  };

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
      {/* Header */}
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
          <Typography
            typography="s1"
            fontWeight={600}
            color="text.primary"
          >
            Scaling &amp; Concurrency
          </Typography>
          <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
            Scale cleanly from zero idle cost to burst concurrency with per-replica caps.
          </Typography>
        </Box>
        <Chip
          size="small"
          data-testid="scaling-mode-badge"
          label={isScaleToZero ? "Scale-to-Zero · $0 idle" : `Always-Warm · ${scaling.minReplicas} min`}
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

      {/* Mode segmented toggle: Scale-to-Zero vs Always-Warm */}
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
        <Typography typography="s3" fontWeight={600} color="text.secondary">
          Minimum replicas mode
        </Typography>
        <Box sx={{ display: "flex", alignItems: "center", gap: 1.5, flexWrap: "wrap" }}>
          <ButtonGroup
            size="small"
            variant="outlined"
            disabled={disabled}
            aria-label="Minimum replica mode"
          >
            <Button
              data-testid="scaling-mode-zero"
              variant={isScaleToZero ? "contained" : "outlined"}
              color={isScaleToZero ? "primary" : "inherit"}
              onClick={() => update({ minReplicas: 0 })}
            >
              Scale to zero ($0 idle)
            </Button>
            <Button
              data-testid="scaling-mode-warm"
              variant={!isScaleToZero ? "contained" : "outlined"}
              color={!isScaleToZero ? "primary" : "inherit"}
              onClick={() =>
                update({
                  minReplicas: Math.max(1, scaling.minReplicas || 1),
                  maxReplicas: Math.max(scaling.maxReplicas, 1),
                })
              }
            >
              Always warm (1+)
            </Button>
          </ButtonGroup>
        </Box>
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="scaling-warm-estimate"
          sx={{ fontVariantNumeric: "tabular-nums" }}
        >
          {warmReplicaEstimateCopy(scaling.minReplicas)}
        </Typography>
      </Box>

      {/* Numeric controls grid */}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", sm: "repeat(2, minmax(0, 1fr))" },
          gap: 2,
        }}
      >
        {/* Min replicas */}
        <TextField
          size="small"
          type="number"
          label="Min replicas"
          disabled={disabled}
          value={scaling.minReplicas}
          onChange={(e) => setNumeric("minReplicas", e.target.value)}
          error={Boolean(problems.minReplicas)}
          helperText={
            problems.minReplicas ||
            (isScaleToZero
              ? "0 = spins down when idle ($0 idle)"
              : `Pinned warm replicas (~$${scaling.minReplicas * 28}/mo)`)
          }
          inputProps={{
            min: 0,
            max: planCap,
            step: 1,
            "aria-label": "Min replicas",
            "data-testid": "scaling-min-replicas",
          }}
          sx={{ "& input": { fontVariantNumeric: "tabular-nums" } }}
        />

        {/* Max replicas */}
        <TextField
          size="small"
          type="number"
          label="Max replicas"
          disabled={disabled}
          value={scaling.maxReplicas}
          onChange={(e) => setNumeric("maxReplicas", e.target.value)}
          error={Boolean(problems.maxReplicas)}
          helperText={
            problems.maxReplicas ||
            `Up to ${planCap} replicas for this workspace`
          }
          inputProps={{
            min: Math.max(1, scaling.minReplicas),
            max: planCap,
            step: 1,
            "aria-label": "Max replicas",
            "data-testid": "scaling-max-replicas",
          }}
          sx={{ "& input": { fontVariantNumeric: "tabular-nums" } }}
        />

        {/* Concurrency per replica */}
        {editableReplicaPolicy ? (
          <TextField
            size="small"
            type="number"
            label="Concurrency per replica"
            disabled={disabled}
            value={scaling.concurrencyPerReplica}
            onChange={(e) => setNumeric("concurrencyPerReplica", e.target.value)}
            error={Boolean(problems.concurrencyPerReplica)}
            helperText={
              problems.concurrencyPerReplica ||
              "Simultaneous in-flight calls per replica (1–100)"
            }
            inputProps={{
              min: 1,
              max: 100,
              step: 1,
              "aria-label": "Concurrency per replica",
              "data-testid": "scaling-concurrency",
            }}
            sx={{ "& input": { fontVariantNumeric: "tabular-nums" } }}
          />
        ) : (
          <Box
            data-testid="scaling-concurrency-default"
            sx={{
              px: 1.5,
              py: 1,
              borderRadius: 1,
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.default",
            }}
          >
            <Typography typography="s3" color="text.secondary">
              Concurrency per replica (server default)
            </Typography>
            <Typography
              typography="s1"
              fontWeight={600}
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              {DEFAULT_SCALING.concurrencyPerReplica} concurrent calls / replica
            </Typography>
            <Typography typography="s3" color="text.secondary">
              Managed by the deployment runtime.
            </Typography>
          </Box>
        )}

        {/* Idle scale-to-zero timeout (shown when minReplicas === 0) */}
        {isScaleToZero &&
          (editableReplicaPolicy ? (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
              <TextField
                size="small"
                type="number"
                label="Idle scale-to-zero (seconds)"
                disabled={disabled}
                value={scaling.idleScaleToZeroSeconds}
                onChange={(e) =>
                  setNumeric("idleScaleToZeroSeconds", e.target.value)
                }
                error={Boolean(problems.idleScaleToZeroSeconds)}
                helperText={
                  problems.idleScaleToZeroSeconds ||
                  "Seconds with zero traffic before scaling to 0"
                }
                inputProps={{
                  min: 30,
                  max: 3600,
                  step: 30,
                  "aria-label": "Idle scale-to-zero seconds",
                  "data-testid": "scaling-idle-seconds",
                }}
                sx={{ "& input": { fontVariantNumeric: "tabular-nums" } }}
              />
              <Box sx={{ display: "flex", gap: 0.75, flexWrap: "wrap" }}>
                {IDLE_TIMEOUT_PRESETS.map((sec) => {
                  const active = scaling.idleScaleToZeroSeconds === sec;
                  return (
                    <Chip
                      key={sec}
                      size="small"
                      variant={active ? "filled" : "outlined"}
                      color={active ? "primary" : "default"}
                      label={`${sec}s`}
                      disabled={disabled}
                      onClick={() => update({ idleScaleToZeroSeconds: sec })}
                      sx={{
                        cursor: "pointer",
                        fontVariantNumeric: "tabular-nums",
                      }}
                    />
                  );
                })}
              </Box>
            </Box>
          ) : (
            <Box
              data-testid="scaling-idle-default"
              sx={{
                px: 1.5,
                py: 1,
                borderRadius: 1,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.default",
              }}
            >
              <Typography typography="s3" color="text.secondary">
                Idle scale-to-zero (server default)
              </Typography>
              <Typography
                typography="s1"
                fontWeight={600}
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                {DEFAULT_SCALING.idleScaleToZeroSeconds}s idle shutdown
              </Typography>
              <Typography typography="s3" color="text.secondary">
                Applies automatically when min replicas is 0.
              </Typography>
            </Box>
          ))}
      </Box>

      {/* Live Capacity & Rate Preview Strip */}
      <Box
        data-testid="scaling-capacity-strip"
        sx={(theme) => ({
          px: 1.5,
          py: 1.125,
          borderRadius: 1,
          border: "1px solid",
          borderColor: "divider",
          bgcolor:
            theme.palette.mode === "dark"
              ? alpha(theme.palette.common.white, 0.03)
              : alpha(theme.palette.common.black, 0.025),
        })}
      >
        <Typography
          typography="s3"
          color="text.primary"
          sx={{
            fontFamily: MONO,
            fontSize: 12,
            fontVariantNumeric: "tabular-nums",
            overflowWrap: "anywhere",
          }}
        >
          {capacityRateSummary(scaling)}
        </Typography>
      </Box>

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
            disabled={disabled || saveDisabled || !dirty || hasProblems}
            onClick={() => onSave(scaling)}
            data-testid="scaling-save-btn"
          >
            Save scaling settings
          </LoadingButton>
        </Box>
      )}
    </Box>
  );
}

ScalingControlsSection.propTypes = {
  value: PropTypes.shape({
    minReplicas: PropTypes.number,
    maxReplicas: PropTypes.number,
    concurrencyPerReplica: PropTypes.number,
    idleScaleToZeroSeconds: PropTypes.number,
  }),
  onChange: PropTypes.func.isRequired,
  plan: PropTypes.oneOf(["dev", "team", "business", "enterprise"]),
  problems: PropTypes.object,
  onSave: PropTypes.func,
  saving: PropTypes.bool,
  dirty: PropTypes.bool,
  savedNotice: PropTypes.string,
  saveError: PropTypes.string,
  saveConflict: PropTypes.bool,
  saveDisabled: PropTypes.bool,
  scaleMissing: PropTypes.bool,
  onRefresh: PropTypes.func,
  disabled: PropTypes.bool,
  testId: PropTypes.string,
  editableReplicaPolicy: PropTypes.bool,
};
