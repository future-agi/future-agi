import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import Section from "../components/Section";
import {
  SANDBOX_COMPUTE_TIERS,
  SANDBOX_GPU_TIERS,
  hourlyComputeUsd,
  sandboxComputeTier,
  sandboxRateText,
} from "../lib/pricing";

const CPU_OPTIONS = [0.5, 1, 2, 4, 8, 16];
const RAM_GIB_OPTIONS = [1, 2, 4, 8, 16, 32];

/**
 * The sizes to pick from: the usual ones up to what the server allows for one
 * sandbox, and always the size the sandbox has now.
 */
function choices(usual, current, max) {
  const allowed = usual.filter(
    (value) => !Number.isFinite(max) || value <= max,
  );
  return [...new Set([...allowed, current])].sort((a, b) => a - b);
}

/** 1536 MiB is 1.5, so a size that is no whole number of GiB is kept as it is. */
const toGib = (memoryMb) => Number(memoryMb) / 1024;

const BILLING_ID_TO_API_GPU_ID = Object.freeze({
  t4: "T4",
  l4: "L4",
  a10g: "A10G",
  l40s: "L40S",
  a100_40gb: "A100-40GB",
  a100_80gb: "A100-80GB",
  h100: "H100",
  h200: "H200",
  b200: "B200",
});

const GPU_TIERS = [
  { id: "none", billingId: "none", label: "None (CPU only)", hourlyUsd: 0 },
  ...SANDBOX_GPU_TIERS.map((tier) => ({
    id:
      BILLING_ID_TO_API_GPU_ID[tier.id] ||
      tier.id.toUpperCase().replace(/_/g, "-"),
    billingId: tier.id,
    label: tier.displayName.includes("GB")
      ? tier.displayName
      : `${tier.displayName} (${tier.vramGb} GB)`,
    hourlyUsd: tier.usdPerGpuHour,
  })),
];

function resolveOfferedGpuTiers(caps, currentGpu) {
  const noneOption = GPU_TIERS[0];
  const allAccelerators = GPU_TIERS.slice(1);

  if (caps && typeof caps === "object") {
    if (caps.gpu === false || caps.gpuSupported === false) {
      if (currentGpu && currentGpu !== "none") {
        const attached = allAccelerators.find((t) => t.id === currentGpu);
        return attached ? [noneOption, attached] : [noneOption];
      }
      return [];
    }

    const advertised = Array.isArray(caps.gpuTiers)
      ? caps.gpuTiers
      : Array.isArray(caps.gpus)
        ? caps.gpus
        : null;
    if (advertised) {
      const allowed = new Set(
        advertised.map((item) =>
          String(typeof item === "string" ? item : item?.id || "")
            .trim()
            .toUpperCase(),
        ),
      );
      const matched = allAccelerators.filter(
        (tier) =>
          allowed.has(tier.id.toUpperCase()) ||
          allowed.has(tier.billingId.toUpperCase()),
      );
      if (matched.length > 0) {
        return [noneOption, ...matched];
      }
      if (currentGpu && currentGpu !== "none") {
        const attached = allAccelerators.find((t) => t.id === currentGpu);
        return attached ? [noneOption, attached] : [noneOption];
      }
      return [];
    }

    if (caps.gpu === true || caps.gpuSupported === true) {
      return GPU_TIERS;
    }

    // Host capabilities provided with no GPU runtime advertised: do not offer GPUs.
    if (currentGpu && currentGpu !== "none") {
      const attached = allAccelerators.find((t) => t.id === currentGpu);
      return attached ? [noneOption, attached] : [noneOption];
    }
    return [];
  }

  return GPU_TIERS;
}

function formatAppliedMemory(memoryMb) {
  if (memoryMb >= 1024 && memoryMb % 1024 === 0) {
    return `${memoryMb / 1024} GiB`;
  }
  if (memoryMb >= 1024) {
    return `${Number((memoryMb / 1024).toFixed(1))} GiB`;
  }
  return `${Math.round(memoryMb)} MiB`;
}

/**
 * No answer, one that broke off (the browser's TypeError), or a gateway that
 * gave up: the server may have done it all the same.
 */
const NO_ANSWER_CODES = new Set([
  "network_error",
  "malformed_response",
  "omega_remote_timeout",
  "omega_remote_unreachable",
  "omega_gateway_failure",
]);
const isUnanswered = (err) =>
  err?.name === "TypeError" ||
  err?.status === 504 ||
  (err?.status === 502 && !err.code) ||
  NO_ANSWER_CODES.has(err?.code);

function formatResizeError(err, hasPlan) {
  const status = err?.status;
  const code = String(err?.code || err?.error?.code || "").toLowerCase();
  const message = err?.message || "";
  if (isUnanswered(err))
    return "It is not known whether the size was changed. This page asks for the size again by itself, and this message goes once the new size is there.";
  const { field, max } = err?.detail ?? {};
  if (Number.isFinite(max) && (field === "cpu" || field === "memoryMb")) {
    const most = field === "cpu" ? `${max} vCPU` : formatAppliedMemory(max);
    return `One sandbox can have at most ${most} here. Pick a smaller size.`;
  }
  if (
    status === 422 ||
    code === "quota_exceeded" ||
    /quota[_\s-]*exceeded/i.test(message)
  ) {
    if (!hasPlan) return message || "This size is not allowed here.";
    return message
      ? `Plan quota exceeded: ${message}`
      : "Plan quota exceeded for the requested CPU, memory, or GPU resources.";
  }
  if (status === 501) {
    return message || "Live GPU attach/detach is not supported on this host.";
  }
  return message || "Failed to apply live resize.";
}

/** The server compares with the size it really had; this page may be behind. */
const DIRECTIONS = Object.freeze({
  upscale: "Upscale",
  downscale: "Downscale",
  unchanged: "Unchanged",
});

/** What was picked, when it is still offered and not what it has now. */
const change = (picked, current, offered) =>
  picked !== null && picked !== current && offered.includes(picked)
    ? picked
    : null;

/**
 * Live vertical resize control for CPU, memory, and host-supported GPU tiers.
 * `showRate`: whether this deployment charges for sandboxes by the hour.
 * `onResized` gets the sandbox from the server's answer, so the page shows the
 * new size at once.
 */
export default function LiveResizePanel({
  sandbox,
  caps,
  onResize,
  onResized,
  showRate = true,
}) {
  const api = useSandboxesApi();
  const initialCpu = Number(sandbox?.limits?.cpus ?? 2);
  const initialGib = toGib(sandbox?.limits?.memoryMb ?? 4096);
  const initialGpu = sandbox?.gpu || "none";
  const [pickedCpu, setCpu] = useState(null);
  const [pickedGib, setRamGib] = useState(null);
  const [pickedGpu, setGpu] = useState(null);
  // The server then refuses every other size, also its named ones.
  const fixed = caps?.customLimits === false;
  const asleep = Boolean(sandbox?.state) && sandbox.state !== "active";
  // Nothing can be picked then, so the box shows the size the sandbox has.
  const closed = fixed || asleep;
  const canMakeAnother =
    !caps?.createRefusal &&
    (caps?.sizes ?? [{}]).some(
      (size) =>
        size.available !== false &&
        (size.cpus !== initialCpu || size.memoryMb !== initialGib * 1024),
    );
  const cpuChoices = choices(CPU_OPTIONS, initialCpu, caps?.limits?.max?.cpus);
  const ramChoices = choices(
    RAM_GIB_OPTIONS,
    initialGib,
    toGib(caps?.limits?.max?.memoryMb),
  );
  // Only what was picked is sent. The rest is left to the server: somebody else
  // may have changed it since this page last looked.
  const newCpu = closed ? null : change(pickedCpu, initialCpu, cpuChoices);
  const newGib = closed ? null : change(pickedGib, initialGib, ramChoices);
  const cpu = newCpu ?? initialCpu;
  const ramGib = newGib ?? initialGib;
  const [receipt, setReceipt] = useState(null);
  const [resizeError, setResizeError] = useState(null);
  const [applying, setApplying] = useState(false);

  const offeredGpuTiers = useMemo(
    () => resolveOfferedGpuTiers(caps, initialGpu),
    [caps, initialGpu],
  );
  const canSelectGpu = offeredGpuTiers.length > 0;
  const newGpu = closed
    ? null
    : change(
        pickedGpu,
        initialGpu,
        offeredGpuTiers.map((tier) => tier.id),
      );
  const gpu = newGpu ?? initialGpu;
  const gpuChanged = newGpu !== null;
  const changed = newCpu !== null || newGib !== null || gpuChanged;
  const locked = applying || closed;

  const initialGpuRate = useMemo(
    () => GPU_TIERS.find((g) => g.id === initialGpu)?.hourlyUsd ?? 0,
    [initialGpu],
  );
  const gpuRate = useMemo(
    () => GPU_TIERS.find((g) => g.id === gpu)?.hourlyUsd ?? 0,
    [gpu],
  );
  const computeTier = sandboxComputeTier(sandbox?.computeTier);
  const nextHourly = hourlyComputeUsd(cpu, ramGib * 1024, computeTier) + gpuRate;
  const currentHourly =
    hourlyComputeUsd(initialCpu, initialGib * 1024, computeTier) + initialGpuRate;
  const delta = nextHourly - currentHourly;
  const direction =
    delta > 0.0001 ? "Upscale" : delta < -0.0001 ? "Downscale" : "Unchanged";

  // Once the sandbox has what was picked, whoever changed it, no choice is
  // left. A message about a change was about the size before.
  useEffect(() => {
    const unlessItIs = (current) => (picked) =>
      picked === current ? null : picked;
    setCpu(unlessItIs(initialCpu));
    setRamGib(unlessItIs(initialGib));
    setGpu(unlessItIs(initialGpu));
    setResizeError(null);
  }, [initialCpu, initialGib, initialGpu]);
  /** Picking the size it has is no choice, also when that size changes later. */
  const pick = (set, current) => (value) => {
    set(value === current ? null : value);
    setResizeError(null);
  };
  const pickCpu = pick(setCpu, initialCpu);
  const pickGib = pick(setRamGib, initialGib);
  const pickGpu = pick(setGpu, initialGpu);

  const handleApply = async () => {
    setApplying(true);
    setResizeError(null);
    const nextGpu = gpu === "none" ? null : gpu;
    const detachingGpu = gpuChanged && nextGpu === null;
    const payload = {
      ...(newCpu === null ? {} : { cpu: newCpu }),
      ...(newGib === null ? {} : { memoryMb: Math.round(newGib * 1024) }),
      ...(gpuChanged ? { gpu: nextGpu } : {}),
    };
    try {
      let response = null;
      if (typeof onResize === "function") {
        response = await onResize(payload);
      } else if (typeof api?.resize === "function") {
        response = detachingGpu
          ? await api.resize(sandbox.id, payload, { allowGpuDetach: true })
          : await api.resize(sandbox.id, payload);
      } else {
        throw new Error("Live resize API is not available on this deployment.");
      }
      if (response && typeof response === "object" && response.error) {
        const err = new Error(
          typeof response.error === "string"
            ? response.error
            : response.error.message || "Resize request was rejected.",
        );
        if (typeof response.error === "object" && response.error.code) {
          err.code = response.error.code;
        }
        throw err;
      }

      const serverLimits =
        response?.sandbox?.limits || response?.limits || null;
      const serverCpuRaw = serverLimits?.cpus ?? serverLimits?.cpu;
      const serverCpu =
        serverCpuRaw !== undefined &&
        serverCpuRaw !== null &&
        Number.isFinite(Number(serverCpuRaw))
          ? Number(serverCpuRaw)
          : null;
      const serverMemRaw = serverLimits?.memoryMb;
      const serverMemMb =
        serverMemRaw !== undefined &&
        serverMemRaw !== null &&
        Number.isFinite(Number(serverMemRaw))
          ? Number(serverMemRaw)
          : null;
      const serverGpu =
        response?.sandbox?.gpu !== undefined
          ? response.sandbox.gpu
          : response?.gpu !== undefined
            ? response.gpu
            : undefined;
      const serverHourlyUsd =
        [
          response?.resize?.hourlyRateUsd,
          response?.receipt?.hourlyRateUsd,
          response?.hourlyRateUsd,
        ].find((rate) => typeof rate === "number") ?? null;

      setReceipt({
        direction: DIRECTIONS[response?.resize?.direction] ?? direction,
        hasServerLimits: serverCpu !== null || serverMemMb !== null,
        cpu: serverCpu,
        memoryMb: serverMemMb,
        gpu: serverGpu,
        serverHourlyUsd,
        at: new Date().toLocaleTimeString(),
      });
      setCpu(null);
      setRamGib(null);
      setGpu(null);
      onResized?.(response?.sandbox ?? null);
    } catch (err) {
      setReceipt(null);
      setResizeError(formatResizeError(err, showRate));
      if (isUnanswered(err)) onResized?.(null);
    } finally {
      setApplying(false);
    }
  };

  if (sandbox?.state === "destroyed" || sandbox?.readOnly) return null;

  return (
    <Section
      title="Elastic vertical resize"
      caption={
        showRate
          ? "Adjust CPU, memory, and supported GPU resources for this sandbox. Billing reflects the applied limits ($0.00 while paused)."
          : "Adjust CPU, memory, and supported GPU resources for this sandbox while it runs."
      }
      testId="sandbox-live-resize"
    >
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "1fr",
              sm: canSelectGpu ? "1fr 1fr 1.5fr" : "1fr 1fr",
            },
            gap: 1.25,
          }}
        >
          <TextField
            select
            size="small"
            label="vCPU"
            value={cpu}
            disabled={locked}
            onChange={(e) => pickCpu(Number(e.target.value))}
            inputProps={{ "data-testid": "resize-cpu-select" }}
          >
            {cpuChoices.map((v) => (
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
            disabled={locked}
            onChange={(e) => pickGib(Number(e.target.value))}
            inputProps={{ "data-testid": "resize-ram-select" }}
          >
            {ramChoices.map((v) => (
              <MenuItem key={v} value={v}>
                {formatAppliedMemory(Math.round(v * 1024))}
              </MenuItem>
            ))}
          </TextField>
          {canSelectGpu && (
            <TextField
              select
              size="small"
              label="GPU accelerator"
              value={gpu}
              disabled={locked}
              onChange={(e) => pickGpu(e.target.value)}
              inputProps={{ "data-testid": "resize-gpu-select" }}
            >
              {offeredGpuTiers.map((tier) => (
                <MenuItem key={tier.id} value={tier.id}>
                  {tier.label}
                  {showRate && tier.hourlyUsd > 0
                    ? ` · $${tier.hourlyUsd.toFixed(2)}/h`
                    : ""}
                </MenuItem>
              ))}
            </TextField>
          )}
        </Box>

        {!canSelectGpu && (
          <Typography
            typography="s3"
            color="text.secondary"
            data-testid="resize-gpu-unavailable"
          >
            CPU-only host: GPU accelerators are not advertised on this
            deployment.
          </Typography>
        )}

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
            {showRate && (
              <Typography
                typography="s2"
                fontWeight={600}
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                Estimated rate: {computeTier.label} ${nextHourly.toFixed(4)}/h ({direction})
                {Object.values(SANDBOX_COMPUTE_TIERS).map((tier) => (
                  <Typography
                    key={tier.id}
                    component="span"
                    display="block"
                    typography="s3"
                    color="text.secondary"
                  >
                    {tier.label}: {sandboxRateText(tier)}
                  </Typography>
                ))}
              </Typography>
            )}
            {changed && (
              <Typography
                typography="s3"
                color="text.secondary"
                sx={{ fontFamily: "monospace" }}
              >
                omega sandbox resize {sandbox.id}
                {newCpu !== null ? ` --cpu ${cpu}` : ""}
                {newGib !== null
                  ? ` --memory ${Math.round(ramGib * 1024)}`
                  : ""}
                {gpuChanged ? ` --gpu ${gpu}` : ""}
              </Typography>
            )}
          </Box>
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={handleApply}
            disabled={locked || !changed}
            data-testid="resize-apply-button"
          >
            {applying ? "Applying..." : "Apply live resize"}
          </Button>
        </Box>

        {asleep && !fixed && (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="resize-asleep"
          >
            The size can only be changed while the sandbox runs. Resume it
            first.
          </Typography>
        )}
        {fixed && (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="resize-fixed"
          >
            {canMakeAnother
              ? "Only the named sizes are offered here, so a sandbox keeps the size it has now. To get another size, make a new sandbox."
              : "The size of a sandbox can't be changed here. It keeps the size it has now."}
          </Typography>
        )}
        {newGib !== null && newGib < initialGib && (
          <Typography
            typography="s2"
            color="warning.main"
            data-testid="resize-less-memory"
          >
            Programs in this sandbox that use more than{" "}
            {formatAppliedMemory(Math.round(newGib * 1024))} now can be ended by
            this.
          </Typography>
        )}

        {/* Not when the sandbox got the size before the message came. */}
        {resizeError && changed && (
          <Alert severity="error" data-testid="resize-error">
            {resizeError}
          </Alert>
        )}

        {receipt && (
          <Alert severity="success" data-testid="resize-receipt">
            {receipt.hasServerLimits ? (
              <>
                {receipt.direction} applied at {receipt.at}:{" "}
                {receipt.cpu !== null
                  ? `${receipt.cpu} vCPU`
                  : "vCPU unchanged"}
                {" / "}
                {receipt.memoryMb !== null
                  ? formatAppliedMemory(receipt.memoryMb)
                  : "memory unchanged"}
                {receipt.gpu !== undefined
                  ? receipt.gpu
                    ? ` / ${receipt.gpu}`
                    : " / CPU-only"
                  : ""}
                {showRate && receipt.serverHourlyUsd !== null
                  ? ` ($${receipt.serverHourlyUsd.toFixed(4)}/h)`
                  : ""}
                .
              </>
            ) : (
              <>
                {receipt.direction} acknowledged at {receipt.at}. Refresh to
                confirm applied server limits.
              </>
            )}
          </Alert>
        )}
      </Box>
    </Section>
  );
}

LiveResizePanel.propTypes = {
  sandbox: PropTypes.object.isRequired,
  caps: PropTypes.object,
  onResize: PropTypes.func,
  onResized: PropTypes.func,
  showRate: PropTypes.bool,
};
