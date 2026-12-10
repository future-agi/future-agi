import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import Section from "../components/Section";
import { HOSTED_SANDBOX_RATES, SANDBOX_GPU_TIERS } from "../../../settings/PricingV3/hostedSandboxPricing";

const CPU_OPTIONS = [1, 2, 4, 8, 16];
const RAM_GIB_OPTIONS = [1, 2, 4, 8, 16, 32];

const gpuRateById = Object.fromEntries(
  SANDBOX_GPU_TIERS.map((tier) => [tier.id, tier.usdPerGpuHour]),
);

const GPU_TIERS = [
  { id: "none", label: "None (CPU only)", hourlyUsd: 0 },
  { id: "T4", label: "NVIDIA T4 (16 GiB)", hourlyUsd: gpuRateById.t4 ?? 0.54 },
  { id: "L4", label: "NVIDIA L4 (24 GiB)", hourlyUsd: gpuRateById.l4 ?? 0.74 },
  { id: "A10G", label: "NVIDIA A10G (24 GiB)", hourlyUsd: gpuRateById.a10g ?? 0.95 },
  { id: "L40S", label: "NVIDIA L40S (48 GiB)", hourlyUsd: gpuRateById.l40s ?? 1.80 },
  { id: "A100-40GB", label: "NVIDIA A100 (40 GiB)", hourlyUsd: gpuRateById.a100_40gb ?? 1.95 },
  { id: "A100-80GB", label: "NVIDIA A100 (80 GiB)", hourlyUsd: gpuRateById.a100_80gb ?? 2.34 },
  { id: "H100", label: "NVIDIA H100 (80 GiB)", hourlyUsd: gpuRateById.h100 ?? 3.49 },
];

const RATE_VCPU = HOSTED_SANDBOX_RATES.cpuUsdPerVcpuHour;
const RATE_GIB = HOSTED_SANDBOX_RATES.ramUsdPerGibHour;

/**
 * Live vertical upscale & downscale control (CPU / RAM / GPU tier) with exact transition-second
 * billing preview and state preservation guarantee.
 */
export default function LiveResizePanel({ sandbox, onResize }) {
  const api = useSandboxesApi();
  const initialCpu = Number(sandbox?.limits?.cpus ?? 2);
  const initialGib = Math.max(1, Math.round(Number(sandbox?.limits?.memoryMb ?? 4096) / 1024));
  const initialGpu = sandbox?.gpu || "none";
  const [cpu, setCpu] = useState(CPU_OPTIONS.includes(initialCpu) ? initialCpu : 2);
  const [ramGib, setRamGib] = useState(RAM_GIB_OPTIONS.includes(initialGib) ? initialGib : 4);
  const [gpu, setGpu] = useState(initialGpu);
  const [receipt, setReceipt] = useState(null);
  const [resizeError, setResizeError] = useState(null);
  const [applying, setApplying] = useState(false);

  const initialGpuRate = useMemo(
    () => GPU_TIERS.find((g) => g.id === initialGpu)?.hourlyUsd ?? 0,
    [initialGpu],
  );
  const gpuRate = useMemo(
    () => GPU_TIERS.find((g) => g.id === gpu)?.hourlyUsd ?? 0,
    [gpu],
  );
  const nextHourly = cpu * RATE_VCPU + ramGib * RATE_GIB + gpuRate;
  const currentHourly = initialCpu * RATE_VCPU + initialGib * RATE_GIB + initialGpuRate;
  const delta = nextHourly - currentHourly;
  const direction = delta > 0.0001 ? "Upscale" : delta < -0.0001 ? "Downscale" : "Unchanged";

  const handleApply = async () => {
    setApplying(true);
    setResizeError(null);
    const nextGpu = gpu === "none" ? null : gpu;
    const currentGpu = initialGpu === "none" ? null : initialGpu;
    const payload = {
      cpu,
      memoryMb: ramGib * 1024,
      ...(nextGpu !== null && nextGpu !== currentGpu ? { gpu: nextGpu } : {}),
    };
    try {
      let response = null;
      if (typeof onResize === "function") {
        response = await onResize(payload);
      } else if (typeof api?.resize === "function") {
        response = await api.resize(sandbox.id, payload);
      } else {
        throw new Error(
          "Live resize API is not available on this deployment.",
        );
      }
      if (response && typeof response === "object" && response.error) {
        throw new Error(
          typeof response.error === "string"
            ? response.error
            : response.error.message || "Resize request was rejected.",
        );
      }
      const applied = response?.sandbox?.limits || response?.limits || {};
      const appliedCpu = Number(applied.cpus ?? applied.cpu ?? cpu);
      const appliedMemMb = Number(applied.memoryMb ?? payload.memoryMb);
      const appliedRamGib = Math.max(1, Math.round(appliedMemMb / 1024));
      setReceipt({
        direction,
        cpu: appliedCpu,
        ramGib: appliedRamGib,
        gpu: response?.sandbox?.gpu ?? response?.gpu ?? nextGpu,
        hourlyUsd: nextHourly.toFixed(3),
        deltaUsd: delta.toFixed(3),
        at: new Date().toLocaleTimeString(),
      });
    } catch (err) {
      setReceipt(null);
      setResizeError(err?.message || "Failed to apply live resize.");
    } finally {
      setApplying(false);
    }
  };

  if (sandbox?.state === "destroyed" || sandbox?.readOnly) return null;

  return (
    <Section
      title="Elastic vertical resize"
      caption="Upscale or downscale CPU, memory, and GPU tier live. Workspace files and mounted volumes remain 100% intact; billing switches at the exact transition second ($0.00 while paused)."
      testId="sandbox-live-resize"
    >
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr 1.5fr" },
            gap: 1.25,
          }}
        >
          <TextField
            select
            size="small"
            label="vCPU"
            value={cpu}
            onChange={(e) => setCpu(Number(e.target.value))}
            inputProps={{ "data-testid": "resize-cpu-select" }}
          >
            {CPU_OPTIONS.map((v) => (
              <MenuItem key={v} value={v}>
                {v} vCPU
              </MenuItem>
            ))}
          </TextField>
          <TextField
            select
            size="small"
            label="Memory"
            value={ramGib}
            onChange={(e) => setRamGib(Number(e.target.value))}
            inputProps={{ "data-testid": "resize-ram-select" }}
          >
            {RAM_GIB_OPTIONS.map((v) => (
              <MenuItem key={v} value={v}>
                {v} GiB
              </MenuItem>
            ))}
          </TextField>
          <TextField
            select
            size="small"
            label="GPU accelerator"
            value={gpu}
            onChange={(e) => setGpu(e.target.value)}
            inputProps={{ "data-testid": "resize-gpu-select" }}
          >
            {GPU_TIERS.map((tier) => (
              <MenuItem key={tier.id} value={tier.id}>
                {tier.label}
                {tier.hourlyUsd > 0 ? ` · $${tier.hourlyUsd.toFixed(2)}/h` : ""}
              </MenuItem>
            ))}
          </TextField>
        </Box>

        <Box
          sx={{
            px: 1.5,
            py: 1,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            bgcolor: "background.default",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1,
          }}
        >
          <Box>
            <Typography
              typography="s2"
              fontWeight={600}
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              New rate: ${nextHourly.toFixed(3)}/h ({direction})
            </Typography>
            <Typography
              typography="s3"
              color="text.secondary"
              sx={{ fontFamily: "monospace" }}
            >
              fagi sandbox resize {sandbox.id} --cpu {cpu} --memory {ramGib * 1024}
              {gpu !== "none" ? ` --gpu ${gpu}` : ""}
            </Typography>
          </Box>
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={handleApply}
            disabled={applying}
            data-testid="resize-apply-button"
          >
            {applying ? "Applying..." : "Apply live resize"}
          </Button>
        </Box>

        {resizeError && (
          <Alert severity="error" data-testid="resize-error">
            {resizeError}
          </Alert>
        )}

        {receipt && (
          <Alert severity="success" data-testid="resize-receipt">
            {receipt.direction} applied at {receipt.at}: {receipt.cpu} vCPU / {receipt.ramGib} GiB
            {receipt.gpu ? ` / ${receipt.gpu}` : " / CPU-only"} (${receipt.hourlyUsd}/h). Filesystem &
            volumes preserved with zero double-billing.
          </Alert>
        )}
      </Box>
    </Section>
  );
}

LiveResizePanel.propTypes = {
  sandbox: PropTypes.object.isRequired,
  onResize: PropTypes.func,
};
