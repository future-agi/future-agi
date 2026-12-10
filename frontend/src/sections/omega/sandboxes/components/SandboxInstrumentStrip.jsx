import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { alpha } from "@mui/material/styles";

function positiveNumber(value) {
  if (value === null || value === undefined || value === "" || typeof value === "boolean") {
    return null;
  }
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : null;
}

function formatNumber(value, maxDecimals = 1) {
  return Number(value.toFixed(maxDecimals)).toString();
}

function formatMemory(totalMb) {
  if (totalMb >= 1024) {
    return `${formatNumber(totalMb / 1024, 1)} GiB`;
  }
  return `${Math.round(totalMb)} MiB`;
}

function formatDurationMs(ms) {
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${formatNumber(ms / 1000, 2)} s`;
}

function hasExplicitGpu(sandbox) {
  const gpu = sandbox?.gpu ?? sandbox?.limits?.gpu ?? null;
  if (typeof gpu === "number") return Number.isFinite(gpu) && gpu > 0;
  if (typeof gpu === "string") {
    const normalized = gpu.trim().toLowerCase();
    return normalized.length > 0 && normalized !== "none" && normalized !== "0";
  }
  return false;
}

function isRunningSandbox(sandbox) {
  if (!sandbox || sandbox.state === "destroyed") return false;
  if (sandbox.pausedAt) return false;
  if (typeof sandbox.state === "string") {
    return sandbox.state === "active";
  }
  return String(sandbox.status || "").toLowerCase() === "running";
}

function readColdStartMs(sandbox) {
  return (
    positiveNumber(sandbox?.coldStartMs) ??
    positiveNumber(sandbox?.startupMs) ??
    positiveNumber(sandbox?.bootDurationMs) ??
    positiveNumber(sandbox?.bootMs) ??
    positiveNumber(sandbox?.meter?.coldStartMs) ??
    positiveNumber(sandbox?.meter?.startupMs)
  );
}

/**
 * Compact KPI strip for Sandboxes derived strictly from live sandbox records:
 * Running, Stopped, Compute Active, and Avg Cold Start (or "—" when not reported).
 */
export default function SandboxInstrumentStrip({ sandboxes = [] }) {
  const liveSandboxes = (Array.isArray(sandboxes) ? sandboxes : []).filter(
    (s) => s && s.state !== "destroyed",
  );
  const runningList = liveSandboxes.filter(isRunningSandbox);
  const runningCount = runningList.length;
  const stoppedCount = Math.max(0, liveSandboxes.length - runningCount);

  let totalCpu = 0;
  let hasCpu = false;
  let totalRamMb = 0;
  let hasRam = false;
  let gpuCount = 0;

  for (const s of runningList) {
    const cpu = positiveNumber(s.limits?.cpus) ?? positiveNumber(s.cpu);
    if (cpu !== null) {
      totalCpu += cpu;
      hasCpu = true;
    }
    const memMb =
      positiveNumber(s.limits?.memoryMb) ??
      (() => {
        const gb = positiveNumber(s.memoryGb);
        return gb !== null ? gb * 1024 : null;
      })();
    if (memMb !== null) {
      totalRamMb += memMb;
      hasRam = true;
    }
    if (hasExplicitGpu(s)) {
      gpuCount += 1;
    }
  }

  const computeParts = [];
  if (hasCpu) computeParts.push(`${formatNumber(totalCpu, 2)} vCPU`);
  if (hasRam) computeParts.push(formatMemory(totalRamMb));
  if (gpuCount > 0) computeParts.push(`${gpuCount}× GPU`);

  const computeText =
    runningCount === 0
      ? "0 vCPU · 0 GiB"
      : computeParts.length > 0
        ? computeParts.join(" · ")
        : "—";

  const computeSub =
    runningCount === 0
      ? "No active containers"
      : computeParts.length > 0
        ? "Allocated container limits"
        : "Limits not reported";

  const coldStartSamples = liveSandboxes
    .map(readColdStartMs)
    .filter((ms) => ms !== null);
  const avgColdStartText =
    coldStartSamples.length > 0
      ? formatDurationMs(
          coldStartSamples.reduce((sum, ms) => sum + ms, 0) /
            coldStartSamples.length,
        )
      : "—";
  const avgColdStartSub =
    coldStartSamples.length > 0
      ? `Measured across ${coldStartSamples.length} sandbox${coldStartSamples.length === 1 ? "" : "es"}`
      : "Not reported";

  const cards = [
    {
      id: "running",
      label: "Running",
      value: String(runningCount),
      sub: runningCount === 1 ? "Active container" : "Active containers",
      dotColor: "success.main",
      pulse: runningCount > 0,
    },
    {
      id: "stopped",
      label: "Stopped",
      value: String(stoppedCount),
      sub: "Paused or hibernated",
      dotColor: "text.disabled",
      pulse: false,
    },
    {
      id: "compute",
      label: "Compute Active",
      value: computeText,
      sub: computeSub,
      dotColor: "primary.main",
      pulse: false,
    },
    {
      id: "cold-start",
      label: "Avg Cold Start",
      value: avgColdStartText,
      sub: avgColdStartSub,
      dotColor: "info.main",
      pulse: false,
    },
  ];

  return (
    <Box
      data-testid="sandbox-instrument-strip"
      sx={{
        mb: 2.5,
        display: "grid",
        gridTemplateColumns: {
          xs: "repeat(2, minmax(0, 1fr))",
          md: "repeat(4, minmax(0, 1fr))",
        },
        gap: 1.5,
      }}
    >
      {cards.map((card) => (
        <Box
          key={card.id}
          data-testid={`sandbox-kpi-${card.id}`}
          sx={(theme) => ({
            px: 2,
            py: 1.5,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1.5,
            bgcolor: "background.paper",
            display: "flex",
            flexDirection: "column",
            gap: 0.5,
            minWidth: 0,
            transition: "border-color 140ms ease, box-shadow 140ms ease",
            "&:hover": {
              borderColor: alpha(theme.palette.primary.main, 0.35),
            },
          })}
        >
          <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
            <Box
              component="span"
              aria-hidden="true"
              sx={{
                width: 7,
                height: 7,
                borderRadius: "50%",
                bgcolor: card.dotColor,
                flexShrink: 0,
                ...(card.pulse && {
                  boxShadow: (theme) =>
                    `0 0 0 3px ${alpha(theme.palette.success.main, 0.2)}`,
                }),
              }}
            />
            <Typography typography="s3" color="text.secondary" fontWeight={500}>
              {card.label}
            </Typography>
          </Box>
          <Typography
            typography="m2"
            fontWeight={600}
            color="text.primary"
            noWrap
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            {card.value}
          </Typography>
          <Typography typography="s3" color="text.secondary" noWrap>
            {card.sub}
          </Typography>
        </Box>
      ))}
    </Box>
  );
}

SandboxInstrumentStrip.propTypes = {
  sandboxes: PropTypes.array,
};
