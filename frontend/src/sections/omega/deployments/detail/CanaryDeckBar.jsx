import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { useDeploymentsApi } from "../api/DeploymentsApiContext";

const STEPS = [1, 5, 25, 50, 100];

const DEFAULT_UNSUPPORTED_MESSAGE =
  "Canary traffic controls are not supported on this deployment runtime yet (HTTP 501).";

const httpStatusOf = (err) =>
  err?.status ?? err?.statusCode ?? err?.response?.status ?? null;

function GateGauge({
  label,
  actualLabel,
  thresholdLabel,
  fillPct,
  notchPct,
  passed,
}) {
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
      <Box
        sx={{
          display: "flex",
          alignItems: "baseline",
          justifyContent: "space-between",
          gap: 1,
        }}
      >
        <Typography typography="s3" color="text.secondary">
          {label}
        </Typography>
        <Typography
          typography="s2"
          fontWeight={600}
          color={
            passed === null
              ? "text.secondary"
              : passed
                ? "success.main"
                : "error.main"
          }
          sx={{ fontVariantNumeric: "tabular-nums" }}
        >
          {actualLabel}
        </Typography>
      </Box>
      <Box
        sx={{
          position: "relative",
          height: 6,
          borderRadius: 0.5,
          bgcolor: "divider",
          overflow: "visible",
        }}
      >
        {fillPct !== null && (
          <Box
            sx={{
              width: `${Math.max(4, Math.min(100, fillPct))}%`,
              height: "100%",
              borderRadius: 0.5,
              bgcolor: passed ? "success.main" : "error.main",
            }}
          />
        )}
        <Box
          title={`Threshold: ${thresholdLabel}`}
          sx={{
            position: "absolute",
            left: `${Math.max(2, Math.min(98, notchPct))}%`,
            top: -3,
            width: 2,
            height: 12,
            bgcolor: "text.primary",
          }}
        />
      </Box>
      <Typography typography="s3" color="text.secondary">
        Gate {thresholdLabel} ·{" "}
        {passed === null ? "Awaiting telemetry" : passed ? "Pass" : "Violation"}
      </Typography>
    </Box>
  );
}

GateGauge.propTypes = {
  label: PropTypes.string.isRequired,
  actualLabel: PropTypes.string.isRequired,
  thresholdLabel: PropTypes.string.isRequired,
  fillPct: PropTypes.number,
  notchPct: PropTypes.number.isRequired,
  passed: PropTypes.bool,
};

/**
 * Eval-Gated Canary Pipeline Bar:
 * Renders real backend canary rollout telemetry and wires Promote / Rollback
 * directly to the deployment canary API. When no active canary exists on the
 * deployment, renders an honest idle state with zero fabricated metrics.
 */
export default function CanaryDeckBar({ deployment, onUpdated }) {
  const api = useDeploymentsApi();
  const canary = deployment?.canary || null;
  const stableRev = canary?.stableRevision ?? deployment?.liveRevision ?? null;
  const canaryRev = canary?.canaryRevision ?? null;

  const [busyAction, setBusyAction] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [unsupportedState, setUnsupportedState] = useState(null);
  const [overrideTrafficPct, setOverrideTrafficPct] = useState(null);
  const [overrideStatus, setOverrideStatus] = useState(null);
  const unsupportedMessage =
    unsupportedState && unsupportedState.deploymentId === deployment?.id
      ? unsupportedState.message
      : "";

  if (!canary || canary.status === "none") {
    return (
      <Box
        data-testid="canary-operations-deck"
        sx={{
          mb: 2,
          px: 2,
          py: 1.5,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          bgcolor: "background.paper",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1,
        }}
      >
        <Box>
          <Typography typography="s1" fontWeight={600}>
            No active canary rollout
          </Typography>
          <Typography typography="s3" color="text.secondary">
            {stableRev
              ? `100% traffic is serving revision ${stableRev}. Progressive canary rollouts appear here when a new revision is staged.`
              : "Progressive canary rollouts appear here once a live revision is staged with a canary split."}
          </Typography>
        </Box>
      </Box>
    );
  }

  const trafficPct =
    overrideTrafficPct ?? Number(canary.trafficPct ?? canary.weightPct ?? 0);
  const status = overrideStatus ?? String(canary.status || "active");
  const metrics = canary.metrics || {};
  const evalScore =
    typeof metrics.evalScorePct === "number" ? metrics.evalScorePct : null;
  const p95Ms = typeof metrics.p95Ms === "number" ? metrics.p95Ms : null;
  const errorRate =
    typeof metrics.errorRatePct === "number" ? metrics.errorRatePct : null;
  const sampleCount =
    typeof metrics.sampleCount === "number" ? metrics.sampleCount : null;

  const handlePromote = async () => {
    if (!deployment?.id || busyAction || unsupportedMessage) return;
    const nextPct = STEPS.find((s) => s > trafficPct) ?? 100;
    setBusyAction("promote");
    setError("");
    setNotice("");
    try {
      const updated = await api.canaryPromote(deployment.id, {
        targetPct: nextPct,
      });
      const resultingPct =
        updated?.canary?.trafficPct ?? updated?.trafficPct ?? nextPct;
      setOverrideTrafficPct(resultingPct);
      if (resultingPct >= 100) {
        setOverrideStatus("promoted");
        setNotice(
          `Promoted revision ${canaryRev ?? ""} to 100% stable traffic.`,
        );
      } else {
        setOverrideStatus("active");
        setNotice(`Canary traffic shifted to ${resultingPct}%.`);
      }
      if (onUpdated) onUpdated(updated);
    } catch (err) {
      if (httpStatusOf(err) === 501) {
        setUnsupportedState({
          deploymentId: deployment.id,
          message: err?.message || DEFAULT_UNSUPPORTED_MESSAGE,
        });
      } else {
        setError(err?.message || "Failed to promote canary step.");
      }
    } finally {
      setBusyAction("");
    }
  };

  const handleRollback = async () => {
    if (!deployment?.id || busyAction || unsupportedMessage) return;
    setBusyAction("rollback");
    setError("");
    setNotice("");
    try {
      const updated = await api.canaryRollback(deployment.id, {
        reason: "Canary rollback triggered from operations deck",
      });
      setOverrideTrafficPct(0);
      setOverrideStatus("rolled_back");
      setNotice(
        `Rolled back canary traffic to stable revision ${stableRev ?? ""}.`,
      );
      if (onUpdated) onUpdated(updated);
    } catch (err) {
      if (httpStatusOf(err) === 501) {
        setUnsupportedState({
          deploymentId: deployment.id,
          message: err?.message || DEFAULT_UNSUPPORTED_MESSAGE,
        });
      } else {
        setError(err?.message || "Failed to roll back canary.");
      }
    } finally {
      setBusyAction("");
    }
  };

  return (
    <Box
      data-testid="canary-operations-deck"
      sx={{
        mb: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
        overflow: "hidden",
      }}
    >
      {/* Top command row */}
      <Box
        sx={{
          px: 2,
          py: 1.5,
          borderBottom: "1px solid",
          borderColor: "divider",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1.5,
        }}
      >
        <Box>
          <Typography typography="s1" fontWeight={600}>
            Eval-gated canary pipeline · r{stableRev ?? "—"} stable vs r
            {canaryRev ?? "—"} canary
          </Typography>
          <Typography
            typography="s3"
            color="text.secondary"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            Split: {100 - trafficPct}% stable / {trafficPct}% canary
          </Typography>
        </Box>
        <Box
          sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}
        >
          {status === "active" && (
            <>
              <Button
                size="small"
                variant="contained"
                color="primary"
                disabled={Boolean(busyAction) || Boolean(unsupportedMessage)}
                onClick={handlePromote}
                data-testid="canary-promote-btn"
              >
                {busyAction === "promote"
                  ? "Promoting…"
                  : "Promote next step"}
              </Button>
              <Button
                size="small"
                variant="outlined"
                color="error"
                disabled={Boolean(busyAction) || Boolean(unsupportedMessage)}
                onClick={handleRollback}
                data-testid="canary-rollback-btn"
              >
                {busyAction === "rollback" ? "Rolling back…" : "Rollback"}
              </Button>
            </>
          )}
        </Box>
      </Box>

      {/* Progressive traffic spine 1 -> 5 -> 25 -> 50 -> 100% */}
      <Box
        sx={{
          px: 2,
          py: 1.25,
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "background.default",
          display: "flex",
          alignItems: "center",
          gap: 1,
          overflowX: "auto",
        }}
      >
        {STEPS.map((stepPct, idx) => {
          const reached = status !== "rolled_back" && trafficPct >= stepPct;
          const active = status === "active" && trafficPct === stepPct;
          return (
            <React.Fragment key={stepPct}>
              <Box
                sx={{
                  px: { xs: 0.85, sm: 1.25 },
                  py: 0.5,
                  border: "1px solid",
                  borderColor: active
                    ? "text.primary"
                    : reached
                      ? "success.main"
                      : "divider",
                  borderRadius: 1,
                  bgcolor: "background.paper",
                  flexShrink: 0,
                }}
              >
                <Typography
                  typography="s3"
                  fontWeight={active || reached ? 600 : 400}
                  color={reached ? "text.primary" : "text.secondary"}
                  sx={{ fontVariantNumeric: "tabular-nums" }}
                >
                  {stepPct}%
                </Typography>
              </Box>
              {idx < STEPS.length - 1 && (
                <Box
                  sx={{
                    flex: 1,
                    minWidth: { xs: 6, sm: 20 },
                    height: 2,
                    bgcolor:
                      reached && trafficPct > stepPct
                        ? "success.main"
                        : "divider",
                  }}
                />
              )}
            </React.Fragment>
          );
        })}
      </Box>

      {/* 3 Ticked Gate Gauges backed by real canary metrics */}
      <Box
        sx={{
          p: 2,
          display: "grid",
          gridTemplateColumns: { xs: "1fr", sm: "repeat(3, minmax(0, 1fr))" },
          gap: 2.5,
        }}
      >
        <GateGauge
          label="Composite eval score"
          actualLabel={evalScore !== null ? `${evalScore.toFixed(1)}%` : "—"}
          thresholdLabel="≥ 88.0%"
          fillPct={evalScore}
          notchPct={88}
          passed={evalScore !== null ? evalScore >= 88 : null}
        />
        <GateGauge
          label="p95 response latency"
          actualLabel={p95Ms !== null ? `${Math.round(p95Ms)} ms` : "—"}
          thresholdLabel="≤ 1,800 ms"
          fillPct={p95Ms !== null ? Math.min(100, (p95Ms / 1800) * 100) : null}
          notchPct={75}
          passed={p95Ms !== null ? p95Ms <= 1800 : null}
        />
        <GateGauge
          label={
            sampleCount !== null
              ? `Error rate (${sampleCount} samples)`
              : "Error rate"
          }
          actualLabel={errorRate !== null ? `${errorRate.toFixed(2)}%` : "—"}
          thresholdLabel="≤ 2.00%"
          fillPct={
            errorRate !== null ? Math.min(100, (errorRate / 4) * 100) : null
          }
          notchPct={50}
          passed={errorRate !== null ? errorRate <= 2 : null}
        />
      </Box>

      {unsupportedMessage && (
        <Box sx={{ px: 2, pb: 1.5 }}>
          <Alert severity="info" data-testid="canary-unsupported">
            {unsupportedMessage}
          </Alert>
        </Box>
      )}
      {error && (
        <Box sx={{ px: 2, pb: 1.5 }}>
          <Alert severity="error" data-testid="canary-error">
            {error}
          </Alert>
        </Box>
      )}
      {notice && (
        <Box sx={{ px: 2, pb: 1.5 }}>
          <Alert
            severity={status === "rolled_back" ? "warning" : "success"}
            data-testid="canary-notice"
          >
            {notice}
          </Alert>
        </Box>
      )}
    </Box>
  );
}

CanaryDeckBar.propTypes = {
  deployment: PropTypes.object.isRequired,
  onUpdated: PropTypes.func,
};
