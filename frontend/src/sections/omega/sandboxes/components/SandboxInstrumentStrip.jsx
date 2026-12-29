import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { alpha } from "@mui/material/styles";

function positiveNumber(value) {
  if (
    value === null ||
    value === undefined ||
    value === "" ||
    typeof value === "boolean"
  ) {
    return null;
  }
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : null;
}

function formatNumber(value, maxDecimals = 1) {
  return Number(value.toFixed(maxDecimals)).toString();
}

function formatMemory(totalMb, partial = false) {
  const suffix = partial ? "+" : "";
  if (totalMb >= 1024) {
    return `${formatNumber(totalMb / 1024, 1)}${suffix} GiB`;
  }
  return `${Math.round(totalMb)}${suffix} MiB`;
}

function formatDurationMs(ms) {
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${formatNumber(ms / 1000, 2)} s`;
}

/**
 * Count GPUs from explicit resource limits first (`limits.gpu`), falling back
 * to top-level `gpu` only when `limits.gpu` is undefined. Never infers GPUs
 * from image names or profile strings.
 */
function explicitGpuCount(sandbox) {
  const gpu =
    sandbox?.limits?.gpu !== undefined
      ? sandbox.limits.gpu
      : (sandbox?.gpu ?? null);
  if (gpu === null || gpu === undefined || typeof gpu === "boolean") return 0;
  if (typeof gpu === "number") {
    return Number.isFinite(gpu) && gpu > 0 ? gpu : 0;
  }
  if (typeof gpu === "object") {
    const count = positiveNumber(gpu.count ?? gpu.quantity);
    if (count !== null) return count;
    const tier = String(gpu.tier ?? gpu.model ?? "").trim().toLowerCase();
    return tier.length > 0 && tier !== "none" && tier !== "0" ? 1 : 0;
  }
  if (typeof gpu === "string") {
    const normalized = gpu.trim().toLowerCase();
    if (!normalized || normalized === "none" || normalized === "0") return 0;
    const numeric = positiveNumber(normalized);
    if (numeric !== null) return numeric;
    const multiMatch = normalized.match(/^(\d+)\s*[x×]\s*\S+/);
    if (multiMatch) {
      const n = positiveNumber(multiMatch[1]);
      if (n !== null) return n;
    }
    return 1;
  }
  return 0;
}

function isRunningSandbox(sandbox) {
  if (!sandbox || sandbox.state === "destroyed") return false;
  if (sandbox.pausedAt) return false;
  if (typeof sandbox.state === "string") {
    return sandbox.state === "active";
  }
  return String(sandbox.status || "").toLowerCase() === "running";
}

function isStoppedSandbox(sandbox) {
  if (!sandbox || sandbox.state === "destroyed") return false;
  if (sandbox.pausedAt) return true;
  const state = String(sandbox.state || sandbox.status || "")
    .trim()
    .toLowerCase();
  return state === "paused" || state === "hibernated" || state === "stopped";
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

function parseTimestampMs(value) {
  if (typeof value === "number" && Number.isFinite(value) && value > 0) {
    return value;
  }
  if (typeof value === "string" && value.trim()) {
    const parsed = Date.parse(value);
    if (Number.isFinite(parsed)) return parsed;
  }
  return null;
}

function formatObservedWindow(timestampsMs, explicitWindow) {
  if (typeof explicitWindow === "string" && explicitWindow.trim()) {
    return explicitWindow.trim();
  }
  if (!timestampsMs.length) return null;
  const minTs = Math.min(...timestampsMs);
  const ageMs = Math.max(0, Date.now() - minTs);
  if (ageMs <= 60 * 60 * 1000) return "Last 1h";
  if (ageMs <= 24 * 60 * 60 * 1000) return "Last 24h";
  if (ageMs <= 7 * 24 * 60 * 60 * 1000) return "Last 7d";
  const days = Math.ceil(ageMs / (24 * 60 * 60 * 1000));
  return `Last ${days}d`;
}

function trimmedStatement(value) {
  return typeof value === "string" ? value.trim() : "";
}

/**
 * Isolation wording for the strip. Prefers the observed per-sandbox provider
 * statements of the rows in scope (running rows, or every live row when none
 * run). The list-level provider describes the deployment default (default size
 * and network policy), not the observed fleet, so it is only shown when rows
 * report nothing and always labelled as the deployment default.
 */
function describeIsolation(scopeSandboxes, listProvider) {
  const rowStatements = scopeSandboxes.map((s) =>
    trimmedStatement(s?.provider?.isolationStatement),
  );
  const distinct = [...new Set(rowStatements.filter(Boolean))];
  if (distinct.length > 1) return "Isolation varies by sandbox";
  if (distinct.length === 1 && rowStatements.every(Boolean)) {
    return distinct[0];
  }
  const deploymentDefault = trimmedStatement(listProvider?.isolationStatement);
  return deploymentDefault ? `Deployment default: ${deploymentDefault}` : "";
}

/**
 * Compact KPI strip for Sandboxes derived strictly from live sandbox records
 * and provider metadata. Hidden when there are no live sandboxes, omits cold-start
 * telemetry unless measured with an observed time window, excludes failed rows
 * from Stopped, and never presents partial limits as a complete fleet total.
 */
export default function SandboxInstrumentStrip({
  sandboxes = [],
  provider = null,
  coldStartWindow = null,
}) {
  const liveSandboxes = (Array.isArray(sandboxes) ? sandboxes : []).filter(
    (s) => s && s.state !== "destroyed",
  );
  if (liveSandboxes.length === 0) return null;

  const runningList = liveSandboxes.filter(isRunningSandbox);
  const runningCount = runningList.length;
  const stoppedCount = liveSandboxes.filter(isStoppedSandbox).length;

  const isolationStatement = describeIsolation(
    runningCount > 0 ? runningList : liveSandboxes,
    provider,
  );

  let totalCpu = 0;
  let reportedCpuCount = 0;
  let totalRamMb = 0;
  let reportedRamCount = 0;
  let reportedLimitSandboxes = 0;
  let gpuCount = 0;

  for (const s of runningList) {
    const cpu = positiveNumber(s.limits?.cpus) ?? positiveNumber(s.cpu);
    if (cpu !== null) {
      totalCpu += cpu;
      reportedCpuCount += 1;
    }
    const memMb =
      positiveNumber(s.limits?.memoryMb) ??
      (() => {
        const gb = positiveNumber(s.memoryGb);
        return gb !== null ? gb * 1024 : null;
      })();
    if (memMb !== null) {
      totalRamMb += memMb;
      reportedRamCount += 1;
    }
    if (cpu !== null || memMb !== null) {
      reportedLimitSandboxes += 1;
    }
    gpuCount += explicitGpuCount(s);
  }

  const partialCpu = reportedCpuCount > 0 && reportedCpuCount < runningCount;
  const partialRam = reportedRamCount > 0 && reportedRamCount < runningCount;
  const partialLimits = partialCpu || partialRam;

  const computeParts = [];
  if (reportedCpuCount > 0) {
    computeParts.push(
      `${formatNumber(totalCpu, 2)}${partialCpu ? "+" : ""} vCPU`,
    );
  }
  if (reportedRamCount > 0) {
    computeParts.push(formatMemory(totalRamMb, partialRam));
  }
  if (gpuCount > 0) {
    computeParts.push(`${formatNumber(gpuCount, 0)}× GPU`);
  }

  const computeText =
    runningCount === 0
      ? "0 vCPU · 0 GiB"
      : computeParts.length > 0
        ? computeParts.join(" · ")
        : "—";

  const computeSub =
    runningCount === 0
      ? isolationStatement || "No active sandboxes"
      : computeParts.length === 0
        ? "Limits not reported"
        : partialLimits
          ? `Partial (${reportedLimitSandboxes}/${runningCount} reported)`
          : isolationStatement || "Reported sandbox limits";

  const coldStartEntries = liveSandboxes
    .map((s) => {
      const ms = readColdStartMs(s);
      if (ms === null) return null;
      const ts =
        parseTimestampMs(s.createdAt) ??
        parseTimestampMs(s.updatedAt) ??
        parseTimestampMs(s.meter?.lastExecAt);
      return { ms, ts };
    })
    .filter(Boolean);

  const observedWindow = formatObservedWindow(
    coldStartEntries.map((e) => e.ts).filter((t) => t !== null),
    coldStartWindow || provider?.coldStartWindow || null,
  );

  const cards = [
    {
      id: "running",
      label: "Running",
      value: String(runningCount),
      sub:
        isolationStatement ||
        (runningCount === 1 ? "Active sandbox" : "Active sandboxes"),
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
      label: "Compute active",
      value: computeText,
      sub: computeSub,
      dotColor: "primary.main",
      pulse: false,
    },
  ];

  if (coldStartEntries.length > 0 && observedWindow) {
    const avgMs =
      coldStartEntries.reduce((sum, entry) => sum + entry.ms, 0) /
      coldStartEntries.length;
    cards.push({
      id: "cold-start",
      label: "Avg cold start",
      value: formatDurationMs(avgMs),
      sub: `${observedWindow} · ${coldStartEntries.length} sandbox${coldStartEntries.length === 1 ? "" : "es"}`,
      dotColor: "info.main",
      pulse: false,
    });
  }

  return (
    <Box
      data-testid="sandbox-instrument-strip"
      sx={{
        mb: 2.5,
        display: "grid",
        gridTemplateColumns: {
          xs: "repeat(2, minmax(0, 1fr))",
          md: `repeat(${cards.length}, minmax(0, 1fr))`,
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
          <Typography
            typography="s3"
            color="text.secondary"
            noWrap
            title={card.sub}
          >
            {card.sub}
          </Typography>
        </Box>
      ))}
    </Box>
  );
}

SandboxInstrumentStrip.propTypes = {
  sandboxes: PropTypes.array,
  provider: PropTypes.shape({
    kind: PropTypes.string,
    isolationStatement: PropTypes.string,
    coldStartWindow: PropTypes.string,
  }),
  coldStartWindow: PropTypes.string,
};
