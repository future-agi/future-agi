import PropTypes from "prop-types";
import { Box, Chip, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import CustomTooltip from "src/components/tooltip";
import { runStatusOf } from "src/utils/runStatus";
import { MODALITY, UNIDENTIFIED_MODALITY } from "../agentTypes";
import { NOT_PROVIDED } from "../myEnvironments.constants";
import { STATUS_META } from "../workspace/runs/runs.constants";

const VALUE_SX = { typography: "s1", color: "text.secondary" };

const NUM_SX = { ...VALUE_SX, fontVariantNumeric: "tabular-nums" };

const DASH = "-";

const Dash = () => (
  <Typography sx={{ typography: "s1", color: "text.disabled" }}>
    {DASH}
  </Typography>
);

const isMissing = (value) => value == null || value === NOT_PROVIDED;

export const NumberCell = ({ getValue }) => {
  const value = getValue?.();
  if (isMissing(value)) return <Dash />;
  return <Typography sx={NUM_SX}>{value}</Typography>;
};
NumberCell.propTypes = { getValue: PropTypes.func };

export const AgentTypeCell = ({ getValue, row }) => {
  // A design's builder picks the type, so until then it isn't decided.
  const m =
    MODALITY[getValue?.()] ||
    (row?.original?.design
      ? { ...UNIDENTIFIED_MODALITY, label: "Not decided yet" }
      : UNIDENTIFIED_MODALITY);
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.75}
      sx={{ minWidth: 0 }}
    >
      <Iconify
        icon={m?.icon}
        width={14}
        sx={{ color: "text.tertiary", flexShrink: 0 }}
      />
      <Typography noWrap sx={{ ...VALUE_SX, minWidth: 0 }}>
        {m?.label}
      </Typography>
    </Stack>
  );
};
AgentTypeCell.propTypes = { getValue: PropTypes.func, row: PropTypes.object };

export const NameCell = ({ row }) => {
  const { name, envVersion, benchmarkRelease } = row?.original || {};
  return (
    <Box sx={{ minWidth: 0, width: "100%" }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        sx={{ minWidth: 0 }}
      >
        <Typography
          noWrap
          sx={{
            typography: "s1",
            fontWeight: "fontWeightMedium",
            color: "text.primary",
            minWidth: 0,
          }}
        >
          {name}
        </Typography>
        {!isMissing(envVersion) && (
          <Typography
            component="span"
            sx={{
              typography: "s3",
              color: "text.tertiary",
              flexShrink: 0,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {envVersion}
          </Typography>
        )}
        {benchmarkRelease && (
          <Chip
            size="small"
            variant="outlined"
            label="Public benchmark"
            sx={{ flexShrink: 0 }}
          />
        )}
        {benchmarkRelease?.isSubset && benchmarkRelease.subsetLabel && (
          <Chip
            size="small"
            color="warning"
            variant="outlined"
            label={benchmarkRelease.subsetLabel}
            sx={{ flexShrink: 0 }}
          />
        )}
      </Stack>
    </Box>
  );
};
NameCell.propTypes = { row: PropTypes.object };

const RAW_SIMULATION_SLUG_RE = /^simulation-[0-9a-f]{6,}$/i;

export const AgentCell = ({ row }) => {
  const agent = row?.original?.agent;
  if (isMissing(agent)) return <Dash />;
  const rawName = agent?.display_name || agent?.label || agent?.name || "";
  if (!rawName) return <Dash />;
  const displayName =
    RAW_SIMULATION_SLUG_RE.test(rawName) &&
    (agent?.display_name || row?.original?.testSubject?.name)
      ? agent?.display_name || row?.original?.testSubject?.name
      : rawName;
  return (
    <CustomTooltip show size="small" arrow title={displayName}>
      <Typography noWrap sx={{ ...VALUE_SX, minWidth: 0 }}>
        {displayName}
      </Typography>
    </CustomTooltip>
  );
};
AgentCell.propTypes = { row: PropTypes.object };

// At most one decimal, as the Runs list's Pass column shows the same rate.
const PERCENT = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });

function lastRunStatusMeta(runState, rawStatus) {
  const key = runState || rawStatus;
  if (!key || key === "finished" || key === "completed") return null;
  const known = STATUS_META[key];
  // `stop_requested` pulses like `cancelling` while keeping its amber role and label.
  const badgeStatus = key === "stop_requested" ? "cancelling" : key;
  if (known) {
    return {
      status: badgeStatus,
      label: known.label,
      role: known.role,
    };
  }
  const fallback = runStatusOf(key);
  return {
    status: badgeStatus,
    label: fallback.label,
    role: fallback.role,
  };
}

export const LastRunCell = ({ row }) => {
  const lastRun = row?.original?.lastRun;
  if (isMissing(lastRun))
    return (
      <Typography sx={{ typography: "s1", color: "text.disabled" }}>
        Not run yet
      </Typography>
    );
  const statusMeta = lastRunStatusMeta(lastRun.runState, lastRun.status);
  if (lastRun.rate != null) {
    const title = [
      lastRun.ordinal != null ? `Run ${lastRun.ordinal}` : null,
      statusMeta?.label ?? null,
      "calls passed",
    ]
      .filter(Boolean)
      .join(" · ");
    return (
      <CustomTooltip show size="small" arrow title={title}>
        <Typography sx={{ ...NUM_SX, color: "text.primary", cursor: "default" }}>
          {`${PERCENT.format(lastRun.rate)}%`}
        </Typography>
      </CustomTooltip>
    );
  }
  const lastCompleted =
    lastRun.lastCompleted?.rate != null ? lastRun.lastCompleted : null;
  if (statusMeta) {
    const latestPart =
      lastRun.ordinal != null
        ? `Run ${lastRun.ordinal} · ${statusMeta.label}`
        : statusMeta.label;
    const completedPart = lastCompleted
      ? lastCompleted.ordinal != null
        ? `Last completed: Run ${lastCompleted.ordinal} (${PERCENT.format(lastCompleted.rate)}%)`
        : `Last completed: ${PERCENT.format(lastCompleted.rate)}%`
      : null;
    const title = [latestPart, completedPart].filter(Boolean).join(" · ");
    return (
      <CustomTooltip show size="small" arrow title={title}>
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="flex-end"
          spacing={0.5}
          sx={{ minWidth: 0, maxWidth: "100%", cursor: "default" }}
        >
          {lastCompleted && (
            <Typography
              component="span"
              sx={{ ...NUM_SX, color: "text.primary", flexShrink: 0 }}
            >
              {`${PERCENT.format(lastCompleted.rate)}%`}
            </Typography>
          )}
          <StatusBadge
            status={statusMeta.status}
            label={statusMeta.label}
            role={statusMeta.role}
            size="sm"
          />
        </Stack>
      </CustomTooltip>
    );
  }
  if (lastCompleted) {
    const title =
      lastCompleted.ordinal != null
        ? `Run ${lastCompleted.ordinal} · calls passed`
        : "Calls passed";
    return (
      <CustomTooltip show size="small" arrow title={title}>
        <Typography sx={{ ...NUM_SX, color: "text.primary", cursor: "default" }}>
          {`${PERCENT.format(lastCompleted.rate)}%`}
        </Typography>
      </CustomTooltip>
    );
  }
  return <Dash />;
};
LastRunCell.propTypes = { row: PropTypes.object };
