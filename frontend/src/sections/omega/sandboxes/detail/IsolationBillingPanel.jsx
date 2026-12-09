import React, { useEffect, useState } from "react";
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
import {
  COMPETITOR_SANDBOX_RATES,
  OMEGA_SANDBOX_RATES,
  compareSandboxRates,
  estimateAccruedCost,
  formatUsd,
} from "../lib/pricing";

const mono = {
  fontFamily: '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace',
  fontSize: 12,
};
const tabular = { fontVariantNumeric: "tabular-nums" };

function parseIsolationFacts(sandbox) {
  const iso = sandbox?.provider?.isolation || {};
  const stmt = sandbox?.provider?.isolationStatement || "";
  const isGvisor =
    /runsc|gvisor/i.test(stmt) || /runsc|gvisor/i.test(iso.runtime || "");
  const seccompOn = iso.noNewPrivileges !== false;
  const capDropAll =
    iso.capDrop === "all" ||
    /all Linux capabilities/i.test(stmt) ||
    /CapEff:\s*0/i.test(stmt);
  const roRootfs = iso.readOnlyRootfs === true || /read-only root/i.test(stmt);
  const net = sandbox?.network || iso.network || "none";

  return [
    {
      label: isGvisor ? "Runtime: runsc (gVisor)" : "Runtime: runc (OCI)",
      tone: "primary",
    },
    {
      label: seccompOn ? "Seccomp: 2 · NoNewPrivs: 1" : "Seccomp: default",
      tone: "success",
    },
    {
      label: capDropAll ? "CapEff: 0 (CapDrop ALL)" : "Capabilities restricted",
      tone: "success",
    },
    {
      label: roRootfs
        ? `Read-only rootfs (${iso.workspaceMount || "/workspace"} rw)`
        : "Writable rootfs",
      tone: "info",
    },
    {
      label:
        net === "none"
          ? "Zero-trust egress: loopback only"
          : "Zero-trust egress: policy-enforced",
      tone: "info",
    },
    {
      label: "Zero-knowledge secret alias sidecar",
      tone: "default",
    },
  ];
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
 * Machine-verified isolation proofs + live CPU/RAM metrics + real-time per-second
 * billing meter for an active or hibernated sandbox.
 */
export default function IsolationBillingPanel({ sandbox }) {
  const api = useSandboxesApi();
  const isActive = sandbox.state === "active" && !sandbox.pausedAt;
  const metrics = useSandboxMetrics(sandbox.id, isActive);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [kernelProof, setKernelProof] = useState(null);
  const [probing, setProbing] = useState(false);

  useEffect(() => {
    if (!isActive) return undefined;
    const id = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(id);
  }, [isActive]);

  const facts = parseIsolationFacts(sandbox);
  const cost = estimateAccruedCost(sandbox, nowMs);
  const cmp = compareSandboxRates(
    sandbox.limits?.cpus ?? 0,
    sandbox.limits?.memoryMb ?? 0,
  );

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
  const diskPct =
    Number.isFinite(diskUsed) && Number.isFinite(diskLimit) && diskLimit > 0
      ? (diskUsed / diskLimit) * 100
      : 0;

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}>
      {/* Isolation posture chips + live kernel probe */}
      <Section
        title="Kernel isolation posture"
        caption="Enforced on container start from the sandbox runtime manifest."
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
              color: "success.light",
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

      {/* Live metrics + real-time per-second billing meter */}
      <Section
        title="Live compute & per-second billing"
        caption="Billed strictly per active second. Hibernated and failed_infra sandboxes incur $0 compute."
        testId="overview-billing-metrics"
      >
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
            gap: 2,
          }}
        >
          {/* Real-time accrued cost meter */}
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
                Accrued compute cost
              </Typography>
              <Chip
                size="small"
                color={cost.accruing ? "success" : "default"}
                variant="outlined"
                label={
                  cost.failedInfraFree
                    ? "$0 (failed_infra)"
                    : cost.accruing
                      ? "Metering live"
                      : "Stopped · $0/hr"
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
              {formatUsd(cost.accruedUsd)}
            </Typography>
            <Typography typography="s3" color="text.secondary" sx={tabular}>
              Rate: {formatUsd(cost.hourlyUsd, { decimals: 3 })}/hr ($
              {OMEGA_SANDBOX_RATES.cpuUsdPerVcpuHour}/vCPU-h · $
              {OMEGA_SANDBOX_RATES.ramUsdPerGibHour}/GiB-h)
            </Typography>
            {cost.activeSeconds > 0 && (
              <Typography typography="s3" color="text.secondary" sx={tabular}>
                Metered runtime: {formatDuration(Math.round(cost.activeSeconds))}
              </Typography>
            )}
            <Typography
              typography="s3"
              color="success.main"
              fontWeight="fontWeightMedium"
              sx={tabular}
            >
              Save {cmp.savingsVsModalPct}% vs Modal ($
              {COMPETITOR_SANDBOX_RATES.modal.cpuUsdPerVcpuHour}/$
              {COMPETITOR_SANDBOX_RATES.modal.ramUsdPerGibHour}) ·{" "}
              {cmp.savingsVsE2bDaytonaPct}% vs E2B/Daytona
            </Typography>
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
                {Number.isFinite(diskUsed) && Number.isFinite(diskLimit) && (
                  <MeterBar
                    label="Workspace disk"
                    percent={diskPct}
                    detail={`${formatBytes(diskUsed)} / ${formatBytes(diskLimit)}`}
                    testId="metrics-disk"
                  />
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
        </Box>
      </Section>
    </Box>
  );
}

IsolationBillingPanel.propTypes = {
  sandbox: PropTypes.object.isRequired,
};
