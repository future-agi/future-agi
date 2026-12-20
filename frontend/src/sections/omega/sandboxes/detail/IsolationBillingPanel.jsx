import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import LinearProgress from "@mui/material/LinearProgress";
import Typography from "@mui/material/Typography";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import { useSandboxMetrics } from "../api/queries";
import SandboxIcon from "../components/SandboxIcon";
import Section from "../components/Section";
import { formatBytes, formatDuration } from "../lib/format";
import { formatUsd } from "../lib/pricing";
import {
  gatewayRefusalCopy,
  isRouteRefusedByGateway,
  isSandboxRouteEnabled,
} from "../lib/routeCapabilities";

const mono = {
  fontFamily: '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace',
  fontSize: 12,
};
const tabular = { fontVariantNumeric: "tabular-nums" };

/**
 * Only render isolation posture claims explicitly reported by the server.
 * Never fabricate or default to secure claims when the runtime sends nothing.
 */
function parseIsolationFacts(sandbox, provider) {
  const iso =
    sandbox?.provider?.isolation ||
    provider?.isolation ||
    sandbox?.isolation ||
    null;
  if (!iso || typeof iso !== "object") return [];

  const facts = [];
  if (typeof iso.runtime === "string" && iso.runtime.trim()) {
    facts.push({ label: `Runtime: ${iso.runtime.trim()}`, tone: "primary" });
  }
  if (iso.noNewPrivileges === true && typeof iso.seccomp === "string" && iso.seccomp.trim()) {
    facts.push({
      label: `Seccomp: ${iso.seccomp.trim()} · NoNewPrivs: 1`,
      tone: "success",
    });
  } else if (iso.noNewPrivileges === true) {
    facts.push({ label: "NoNewPrivs: 1", tone: "success" });
  } else if (typeof iso.seccomp === "string" && iso.seccomp.trim()) {
    facts.push({ label: `Seccomp: ${iso.seccomp.trim()}`, tone: "success" });
  }
  if (iso.capDrop === "all" || iso.capDrop === "ALL") {
    facts.push({ label: "CapDrop: ALL", tone: "success" });
  } else if (typeof iso.capDrop === "string" && iso.capDrop.trim()) {
    facts.push({ label: `CapDrop: ${iso.capDrop.trim()}`, tone: "info" });
  }
  if (iso.readOnlyRootfs === true) {
    facts.push({
      label: iso.workspaceMount
        ? `Read-only rootfs (${iso.workspaceMount} rw)`
        : "Read-only rootfs",
      tone: "info",
    });
  } else if (iso.readOnlyRootfs === false) {
    facts.push({ label: "Writable rootfs", tone: "default" });
  }
  if (typeof iso.network === "string" && iso.network.trim()) {
    const net = iso.network.trim();
    facts.push({
      label: net === "none" ? "Network: loopback only" : `Network: ${net}`,
      tone: "info",
    });
  }
  if (iso.secretAliasSidecar === true) {
    facts.push({ label: "Secret alias sidecar", tone: "default" });
  }
  return facts;
}

/**
 * Extract only server-reported accrued spend. Never synthesizes cost from the
 * browser clock or a client-side rate card.
 */
function readServerBilling(sandbox) {
  const failedInfraFree =
    sandbox?.outcome === "failed_infra" ||
    sandbox?.lastOutcome === "failed_infra";

  const rawSpend =
    sandbox?.billing?.accruedUsd ??
    sandbox?.meter?.accruedUsd ??
    sandbox?.meter?.costUsd;
  const hasServerSpend =
    rawSpend !== null &&
    rawSpend !== undefined &&
    rawSpend !== "" &&
    Number.isFinite(Number(rawSpend));

  const rawWallMs = sandbox?.meter?.wallMs;
  const reportedRuntimeSeconds =
    rawWallMs !== null &&
    rawWallMs !== undefined &&
    Number.isFinite(Number(rawWallMs)) &&
    Number(rawWallMs) > 0
      ? Math.round(Number(rawWallMs) / 1000)
      : null;

  return {
    failedInfraFree,
    accruedUsd: failedInfraFree
      ? 0
      : hasServerSpend
        ? Number(rawSpend)
        : null,
    reportedRuntimeSeconds,
  };
}

function MeterBar({ label, percent, detail, testId }) {
  const clamped = Number.isFinite(percent)
    ? Math.max(0, Math.min(100, percent))
    : 0;
  return (
    <Box data-testid={testId} sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
      <Box sx={{ display: "flex", justifyContent: "space-between", gap: 1 }}>
        <Typography typography="s2" color="text.secondary">
          {label}
        </Typography>
        <Typography typography="s2" color="text.primary" sx={tabular}>
          {detail}
        </Typography>
      </Box>
      <LinearProgress
        variant="determinate"
        value={clamped}
        color={clamped > 85 ? "warning" : "primary"}
        sx={{ height: 6, borderRadius: 1 }}
      />
    </Box>
  );
}

MeterBar.propTypes = {
  label: PropTypes.string.isRequired,
  percent: PropTypes.number,
  detail: PropTypes.string.isRequired,
  testId: PropTypes.string,
};

/**
 * Runtime-reported isolation facts + live CPU/RAM metrics + server-reported
 * compute billing summary for an active or hibernated sandbox.
 */
export default function IsolationBillingPanel({ sandbox, provider, caps = null }) {
  const api = useSandboxesApi();
  const isActive = sandbox.state === "active" && !sandbox.pausedAt;
  const metricsAllowed = isSandboxRouteEnabled(caps, "metrics");
  const metrics = useSandboxMetrics(sandbox.id, isActive && metricsAllowed);
  const metricsRefused = !metricsAllowed || isRouteRefusedByGateway(metrics.error);
  const [kernelProof, setKernelProof] = useState(null);
  const [probing, setProbing] = useState(false);

  const facts = parseIsolationFacts(sandbox, provider);
  const billing = readServerBilling(sandbox);

  const probeKernel = () => {
    if (probing || !isActive || sandbox.readOnly || typeof api.exec !== "function")
      return;
    setProbing(true);
    let out = "";
    const handle = api.exec(
      sandbox.id,
      { command: "grep -E '^(Seccomp|CapEff|NoNewPrivs|Uid):' /proc/self/status" },
      {
        onEvent: (event) => {
          const payload = event?.json ?? event?.data;
          const text = payload?.data ?? payload?.chunk;
          if (event?.event === "stdout" && typeof text === "string") {
            out += text;
          }
        },
      },
    );
    handle.done
      .then(() => {
        const cleaned = out.trim();
        setKernelProof(cleaned || "Probe completed with empty output.");
      })
      .catch((err) => {
        setKernelProof(err?.message || "Kernel probe unavailable.");
      })
      .finally(() => setProbing(false));
  };

  const cpuPct = metrics.data?.cpu?.usedPercent;
  const memUsed = metrics.data?.memory?.usedBytes;
  const memLimit = metrics.data?.memory?.limitBytes;
  const memPct =
    Number.isFinite(memUsed) && Number.isFinite(memLimit) && memLimit > 0
      ? (memUsed / memLimit) * 100
      : 0;
  const diskUsed = metrics.data?.disk?.usedBytes;
  const diskLimit = metrics.data?.disk?.limitBytes;
  const diskEnforced =
    metrics.data?.diskEnforced ?? metrics.data?.disk?.enforced;
  const diskPct =
    Number.isFinite(diskUsed) && Number.isFinite(diskLimit) && diskLimit > 0
      ? (diskUsed / diskLimit) * 100
      : 0;

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}>
      {/* Isolation posture chips (server-reported only) + live kernel probe */}
      <Section
        title="Kernel isolation posture"
        caption="Reported by the sandbox runtime manifest."
        testId="overview-isolation-posture"
        action={
          isActive && !sandbox.readOnly ? (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={probing}
              onClick={probeKernel}
              startIcon={<SandboxIcon name="shield" size={14} />}
              data-testid="isolation-probe-btn"
            >
              {probing ? "Probing..." : "Inspect /proc/self/status"}
            </Button>
          ) : null
        }
      >
        {facts.length > 0 ? (
          <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75 }}>
            {facts.map((fact) => (
              <Chip
                key={fact.label}
                size="small"
                color={fact.tone}
                variant="outlined"
                label={fact.label}
              />
            ))}
          </Box>
        ) : (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="isolation-not-reported"
          >
            Not reported by the runtime.
          </Typography>
        )}
        {kernelProof && (
          <Box
            component="pre"
            data-testid="isolation-kernel-proof"
            sx={{
              mt: 1.5,
              mb: 0,
              p: 1.25,
              borderRadius: 1,
              bgcolor: "grey.925",
              color: "grey.150",
              border: "1px solid",
              borderColor: "divider",
              ...mono,
              overflowX: "auto",
            }}
          >
            {kernelProof}
          </Box>
        )}
      </Section>

      {/* Live metrics + server-reported compute billing */}
      <Section
        title="Compute usage & billing"
        caption="Live container telemetry and server-reported compute metering."
        testId="overview-billing-metrics"
      >
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
            gap: 2,
          }}
        >
          {/* Server-reported accrued spend (never browser-clock estimated) */}
          <Box
            sx={{
              p: 1.5,
              borderRadius: 1,
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.neutral",
              display: "flex",
              flexDirection: "column",
              gap: 0.75,
            }}
          >
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 1,
              }}
            >
              <Typography typography="s3" color="text.secondary">
                Accrued compute spend
              </Typography>
              <Chip
                size="small"
                color="default"
                variant="outlined"
                label={
                  billing.failedInfraFree
                    ? "$0 (failed_infra)"
                    : billing.accruedUsd !== null
                      ? "Reported by billing"
                      : "Metering reported by billing"
                }
              />
            </Box>
            <Typography
              typography="m2"
              fontWeight="fontWeightSemiBold"
              color="text.primary"
              data-testid="sandbox-accrued-cost"
              sx={tabular}
            >
              {billing.accruedUsd !== null ? formatUsd(billing.accruedUsd) : "—"}
            </Typography>
            <Typography typography="s3" color="text.secondary">
              {billing.accruedUsd !== null
                ? "Reported by the billing service for this sandbox."
                : "Metering reported by billing when available."}
            </Typography>
            {billing.reportedRuntimeSeconds !== null && (
              <Typography typography="s3" color="text.secondary" sx={tabular}>
                Reported runtime: {formatDuration(billing.reportedRuntimeSeconds)}
              </Typography>
            )}
          </Box>

          {/* Live CPU / RAM / Disk telemetry */}
          <Box
            sx={{
              p: 1.5,
              borderRadius: 1,
              border: "1px solid",
              borderColor: "divider",
              display: "flex",
              flexDirection: "column",
              justifyContent: "center",
              gap: 1.25,
            }}
          >
            {!isActive ? (
              <Typography typography="s2" color="text.secondary" data-testid="metrics-idle-note">
                Container is not running. Resume this sandbox to stream live CPU
                and memory usage.
              </Typography>
            ) : metrics.data ? (
              <>
                <MeterBar
                  label="CPU usage"
                  percent={cpuPct}
                  detail={`${(cpuPct ?? 0).toFixed(1)}% of ${metrics.data.cpu.limitCpus} vCPU`}
                  testId="metrics-cpu"
                />
                <MeterBar
                  label="Memory usage"
                  percent={memPct}
                  detail={`${formatBytes(memUsed)} / ${formatBytes(memLimit)}`}
                  testId="metrics-memory"
                />
                {diskEnforced === false ? (
                  <Typography
                    typography="s2"
                    color="text.secondary"
                    data-testid="metrics-disk-not-enforced"
                  >
                    No disk limit on this server; shares host disk
                  </Typography>
                ) : (
                  Number.isFinite(diskUsed) &&
                  Number.isFinite(diskLimit) && (
                    <MeterBar
                      label="Workspace disk"
                      percent={diskPct}
                      detail={`${formatBytes(diskUsed)} / ${formatBytes(diskLimit)}`}
                      testId="metrics-disk"
                    />
                  )
                )}
              </>
            ) : metricsRefused ? (
              <Typography typography="s2" color="text.secondary" data-testid="metrics-unavailable-note">
                {gatewayRefusalCopy("Live container metrics")}
              </Typography>
            ) : metrics.isLoading ? (
              <Typography typography="s2" color="text.secondary">
                Sampling live container CPU and memory...
              </Typography>
            ) : (
              <Typography typography="s2" color="text.secondary" data-testid="metrics-unavailable-note">
                Live host container stats are unavailable for this container right now.
              </Typography>
            )}
          </Box>
        </Box>
      </Section>
    </Box>
  );
}

IsolationBillingPanel.propTypes = {
  sandbox: PropTypes.object.isRequired,
  provider: PropTypes.object,
  caps: PropTypes.object,
};
