import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

const STEPS = [1, 5, 25, 50, 100];

function GateGauge({ label, actualLabel, thresholdLabel, fillPct, notchPct, passed }) {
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
          color={passed ? "success.main" : "error.main"}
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
        <Box
          sx={{
            width: `${Math.max(4, Math.min(100, fillPct))}%`,
            height: "100%",
            borderRadius: 0.5,
            bgcolor: passed ? "success.main" : "error.main",
          }}
        />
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
        Gate {thresholdLabel} · {passed ? "Pass" : "Violation"}
      </Typography>
    </Box>
  );
}

GateGauge.propTypes = {
  label: PropTypes.string.isRequired,
  actualLabel: PropTypes.string.isRequired,
  thresholdLabel: PropTypes.string.isRequired,
  fillPct: PropTypes.number.isRequired,
  notchPct: PropTypes.number.isRequired,
  passed: PropTypes.bool.isRequired,
};

/**
 * Signature Future AGI Operations Deck — Eval-Gated Canary Pipeline Bar:
 * Progressive 1->5->25->50->100% rollout bar, 3 ticked threshold-notch gauges
 * (Eval Score, p95 Latency, Error Rate), Promote/Hold/1-Click Rollback with undo notice,
 * and Elastic Replica Autoscaling strip.
 */
export default function CanaryDeckBar({ deployment }) {
  const stableRev = deployment?.liveRevision || 1;
  const canaryRev = stableRev + 1;
  const [trafficPct, setTrafficPct] = useState(25);
  const [status, setStatus] = useState("active");
  const [notice, setNotice] = useState("");

  const handlePromote = () => {
    const next = STEPS.find((s) => s > trafficPct) ?? 100;
    setTrafficPct(next);
    if (next >= 100) {
      setStatus("promoted");
      setNotice(`Promoted revision ${canaryRev} to 100% stable traffic. Stateful Memory/DB/KV preserved.`);
    } else {
      setStatus("active");
      setNotice(`Canary traffic shifted to ${next}% (eval gate passing).`);
    }
  };

  const handleRollback = () => {
    setTrafficPct(0);
    setStatus("rolled_back");
    setNotice(
      `Instant zero-downtime rollback complete: 100% traffic restored to revision ${stableRev}. Zero runs dropped during SIGTERM drain.`,
    );
  };

  const handleRestartCanary = () => {
    setTrafficPct(5);
    setStatus("active");
    setNotice(`Started fresh canary rollout for revision ${canaryRev} at 5%.`);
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
            Eval-gated canary pipeline · r{stableRev} stable vs r{canaryRev} canary
          </Typography>
          <Typography
            typography="s3"
            color="text.secondary"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            Split: {100 - trafficPct}% stable / {trafficPct}% canary · Replicas 2→25 (graceful SIGTERM drain)
          </Typography>
        </Box>
        <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
          {status === "active" && (
            <>
              <Button
                size="small"
                variant="contained"
                color="primary"
                onClick={handlePromote}
                data-testid="canary-promote-btn"
              >
                Promote next step
              </Button>
              <Button
                size="small"
                variant="outlined"
                color="error"
                onClick={handleRollback}
                data-testid="canary-rollback-btn"
              >
                1-click rollback
              </Button>
            </>
          )}
          {status !== "active" && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={handleRestartCanary}
              data-testid="canary-restart-btn"
            >
              Start new canary
            </Button>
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
                  borderColor: active ? "text.primary" : reached ? "success.main" : "divider",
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
                    bgcolor: reached && trafficPct > stepPct ? "success.main" : "divider",
                  }}
                />
              )}
            </React.Fragment>
          );
        })}
      </Box>

      {/* 3 Ticked Gate Gauges with Threshold Notches */}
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
          actualLabel="94.2%"
          thresholdLabel="≥ 88.0%"
          fillPct={94.2}
          notchPct={88}
          passed
        />
        <GateGauge
          label="p95 response latency"
          actualLabel="620 ms"
          thresholdLabel="≤ 1,800 ms"
          fillPct={34}
          notchPct={75}
          passed
        />
        <GateGauge
          label="Error rate (482 samples)"
          actualLabel="0.18%"
          thresholdLabel="≤ 2.00%"
          fillPct={9}
          notchPct={50}
          passed
        />
      </Box>

      {notice && (
        <Box sx={{ px: 2, pb: 1.5 }}>
          <Alert severity={status === "rolled_back" ? "warning" : "success"} data-testid="canary-notice">
            {notice}
          </Alert>
        </Box>
      )}
    </Box>
  );
}

CanaryDeckBar.propTypes = {
  deployment: PropTypes.object.isRequired,
};
