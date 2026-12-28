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
import { formatBytes, formatExactTime } from "../lib/format";
import { sandboxErrorText } from "../lib/offerCopy";
import {
  gatewayRefusalCopy,
  isRouteRefusedByGateway,
  isSandboxRouteEnabled,
} from "../lib/routeCapabilities";

const mono = {
  fontFamily: '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace',
  fontSize: 11,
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
 * Runtime-reported isolation facts and live CPU, memory and disk use for an
 * active or hibernated sandbox. The server says neither what a sandbox has cost
 * nor how long it ran, so neither do these.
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

      <Section
        title="CPU, memory and disk"
        caption="What this sandbox uses right now."
        testId="overview-billing-metrics"
      >
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1.25 }}>
          {!isActive ? (
            <Typography typography="s2" color="text.secondary" data-testid="metrics-idle-note">
              Container is not running. Resume this sandbox to stream live CPU
              and memory usage.
            </Typography>
          ) : metricsRefused ? (
            <Typography typography="s2" color="text.secondary" data-testid="metrics-unavailable-note">
              {gatewayRefusalCopy("Live container metrics")}
            </Typography>
          ) : metrics.error?.status === 409 ? (
            <Typography typography="s2" color="text.secondary" data-testid="metrics-unavailable-note">
              {sandboxErrorText(metrics.error)}
            </Typography>
          ) : metrics.data ? (
            <>
              {metrics.error && (
                <Typography typography="s2" color="text.secondary" data-testid="metrics-old-note">
                  The use could not be read just now. These are the numbers of{" "}
                  {formatExactTime(new Date(metrics.dataUpdatedAt).toISOString())}.
                </Typography>
              )}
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
      </Section>
    </Box>
  );
}

IsolationBillingPanel.propTypes = {
  sandbox: PropTypes.object.isRequired,
  provider: PropTypes.object,
  caps: PropTypes.object,
};
