import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { alpha } from "@mui/material/styles";

/**
 * Clean Modal / E2B-style compact KPI strip for Sandboxes:
 * Running, Stopped, Compute Active, and Avg Cold Start (<1s).
 */
export default function SandboxInstrumentStrip({ sandboxes = [] }) {
  const runningList = sandboxes.filter(
    (s) =>
      (s.state === "active" && !s.pausedAt) ||
      String(s.status || "").toLowerCase() === "running",
  );
  const runningCount = runningList.length;
  const stoppedCount = Math.max(0, sandboxes.length - runningCount);

  const totalCpu = runningList.reduce(
    (sum, s) => sum + Number(s.limits?.cpus ?? s.cpu ?? 1),
    0,
  );
  const totalRamGb = runningList.reduce((sum, s) => {
    if (Number.isFinite(Number(s.memoryGb))) return sum + Number(s.memoryGb);
    return sum + Number(s.limits?.memoryMb ?? 2048) / 1024;
  }, 0);
  const gpuCount = runningList.filter(
    (s) =>
      Boolean(s.gpu) ||
      String(s.profile || s.image || "")
        .toLowerCase()
        .includes("a10g") ||
      String(s.profile || s.image || "")
        .toLowerCase()
        .includes("cuda"),
  ).length;

  const computeText =
    runningCount > 0
      ? `${totalCpu} vCPU · ${Math.round(totalRamGb)} GiB${gpuCount > 0 ? ` · ${gpuCount}× GPU` : ""}`
      : "0 vCPU · 0 GiB";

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
      sub: runningCount > 0 ? "Isolated microVM compute" : "Scale-to-zero idle",
      dotColor: "primary.main",
      pulse: false,
    },
    {
      id: "cold-start",
      label: "Avg Cold Start",
      value: "< 1s",
      sub: "Sub-second snapshot boot",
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
