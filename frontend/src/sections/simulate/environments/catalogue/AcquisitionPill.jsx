import PropTypes from "prop-types";
import { useCallback, useMemo, useState } from "react";
import {
  Box,
  ButtonBase,
  CircularProgress,
  Menu,
  MenuItem,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { useHarnessCatalogue } from "src/api/harness/releases";
import { T12, focusRing } from "../buildDrawer/drawerStyles";
import {
  isAcquisitionFailedOrStale,
  isAcquisitionPausedImport,
  isAcquisitionRunning,
} from "./catalogueParams";

const DEFAULT_POLL_SECONDS = 4;
const MIN_POLL_SECONDS = 2;
const MAX_POLL_SECONDS = 30;

const resolvePillPollInterval = (query) => {
  const results = query?.state?.data?.results;
  if (!Array.isArray(results)) return false;
  const running = results.filter((entry) =>
    isAcquisitionRunning(entry?.acquisition),
  );
  if (running.length === 0) return false;
  const seconds = running
    .map((entry) => entry.acquisition?.poll_after_seconds)
    .filter((val) => typeof val === "number" && Number.isFinite(val));
  const minSeconds = seconds.length > 0 ? Math.min(...seconds) : DEFAULT_POLL_SECONDS;
  return Math.min(MAX_POLL_SECONDS, Math.max(MIN_POLL_SECONDS, minSeconds)) * 1000;
};

const statusLabelFor = (acquisition) => {
  if (!acquisition) return "";
  if (acquisition.stale) return "Taking longer than usual";
  if (acquisition.state === "failed") {
    return "Import failed";
  }
  if (isAcquisitionPausedImport(acquisition)) {
    return "Continue import";
  }
  if (acquisition.state === "certifying") return "Certifying…";
  if (acquisition.state === "locking") return "Sealing…";
  if (acquisition.state === "checking_parity") return "Checking parity…";
  return "Importing…";
};

const pillSummaryLabel = (items) => {
  const running = items.filter((entry) => isAcquisitionRunning(entry.acquisition));
  if (running.length > 0) {
    return `${running.length} importing`;
  }
  const failed = items.filter((entry) =>
    isAcquisitionFailedOrStale(entry.acquisition),
  );
  if (failed.length > 0) {
    return `${failed.length} failed`;
  }
  return items.length === 1
    ? "1 import in progress"
    : `${items.length} imports in progress`;
};

/**
 * Compact status pill that surfaces background upstream prepares and benchmark
 * imports from `GET /catalogue/?acquiring=true`. Clicking jumps straight to the
 * single active entry or opens a picker menu when multiple are active.
 */
export default function AcquisitionPill({ onSelectEntry, enabled = true }) {
  const [anchorEl, setAnchorEl] = useState(null);
  const { data } = useHarnessCatalogue(
    { acquiring: true },
    { enabled, refetchInterval: resolvePillPollInterval },
  );

  const items = useMemo(() => {
    const raw = Array.isArray(data?.results) ? data.results : [];
    return raw.filter((entry) => Boolean(entry?.acquisition));
  }, [data]);

  const handleClick = useCallback(
    (event) => {
      if (items.length === 0) return;
      if (items.length === 1) {
        onSelectEntry?.(items[0]);
        return;
      }
      setAnchorEl(event.currentTarget);
    },
    [items, onSelectEntry],
  );

  const handleMenuPick = useCallback(
    (entry) => {
      setAnchorEl(null);
      onSelectEntry?.(entry);
    },
    [onSelectEntry],
  );

  if (items.length === 0) return null;

  const hasRunning = items.some((entry) =>
    isAcquisitionRunning(entry.acquisition),
  );
  const hasFailed =
    !hasRunning &&
    items.some((entry) => isAcquisitionFailedOrStale(entry.acquisition));

  const tone = hasFailed
    ? {
        color: "status.error.fg",
        bgcolor: "status.error.bg",
        borderColor: "status.error.border",
      }
    : {
        color: "status.info.fg",
        bgcolor: "status.info.bg",
        borderColor: "status.info.border",
      };

  const label = pillSummaryLabel(items);

  return (
    <>
      <ButtonBase
        data-testid="acquisition-pill"
        onClick={handleClick}
        aria-haspopup={items.length > 1 ? "menu" : undefined}
        aria-expanded={anchorEl ? "true" : undefined}
        sx={{
          ...T12,
          fontWeight: 500,
          px: 1,
          height: 26,
          borderRadius: "999px",
          border: "1px solid",
          display: "inline-flex",
          alignItems: "center",
          gap: 0.75,
          whiteSpace: "nowrap",
          flexShrink: 0,
          fontVariantNumeric: "tabular-nums",
          ...tone,
          "&.Mui-focusVisible": focusRing,
        }}
      >
        {hasRunning ? (
          <CircularProgress size={11} color="inherit" />
        ) : (
          <Iconify
            icon={
              hasFailed
                ? "solar:danger-circle-linear"
                : "solar:clock-circle-linear"
            }
            width={13}
          />
        )}
        <Box component="span">{label}</Box>
        {items.length > 1 && (
          <Iconify icon="solar:alt-arrow-down-linear" width={12} />
        )}
      </ButtonBase>

      {items.length > 1 && (
        <Menu
          anchorEl={anchorEl}
          open={Boolean(anchorEl)}
          onClose={() => setAnchorEl(null)}
          anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
          transformOrigin={{ vertical: "top", horizontal: "right" }}
        >
          {items.map((entry) => {
            const running = isAcquisitionRunning(entry.acquisition);
            return (
              <MenuItem
                key={entry.entry_key}
                onClick={() => handleMenuPick(entry)}
                sx={{ minWidth: 220, py: 0.75 }}
              >
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={1}
                  sx={{ width: "100%", minWidth: 0 }}
                >
                  {running ? (
                    <CircularProgress size={12} />
                  ) : (
                    <Iconify
                      icon={
                        isAcquisitionFailedOrStale(entry.acquisition)
                          ? "solar:danger-circle-linear"
                          : "solar:clock-circle-linear"
                      }
                      width={14}
                    />
                  )}
                  <Box sx={{ minWidth: 0, flex: 1 }}>
                    <Typography noWrap sx={{ ...T12, fontWeight: 500 }}>
                      {entry.name}
                    </Typography>
                    <Typography
                      noWrap
                      sx={{ ...T12, color: "text.secondary", fontSize: 11 }}
                    >
                      {statusLabelFor(entry.acquisition)}
                    </Typography>
                  </Box>
                </Stack>
              </MenuItem>
            );
          })}
        </Menu>
      )}
    </>
  );
}

AcquisitionPill.propTypes = {
  onSelectEntry: PropTypes.func,
  enabled: PropTypes.bool,
};
