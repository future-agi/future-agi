import PropTypes from "prop-types";
import { forwardRef } from "react";
import { alpha } from "@mui/material/styles";
import {
  Box,
  Button,
  ButtonBase,
  Chip,
  CircularProgress,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  BTN_SX,
  PANEL_SX,
  T12,
  T13,
  focusRing,
} from "../buildDrawer/drawerStyles";
import InterestAction from "./InterestAction";
import LicenseBadge from "./LicenseBadge";
import {
  formatCardMetaLine,
  isAcquisitionFailedOrStale,
  isAcquisitionPausedImport,
  isAcquisitionRunning,
  labelForFilterValue,
  resolvePrimaryAction,
} from "./catalogueParams";

// The card follows the Build environment drawer's ReadyEnvironmentCard: name and
// agent type, one line of description, a divider, one meta line. The card opens
// on Use with my agent; non-runnable cards surface one server-chosen primary
// action or live acquisition progress.
const CLAMP_SX = {
  ...T12,
  color: "text.secondary",
  mt: 0.75,
  minHeight: "1.4em",
  display: "-webkit-box",
  WebkitLineClamp: 1,
  WebkitBoxOrient: "vertical",
  overflow: "hidden",
};

const TYPE_CHIP_SX = {
  ...T12,
  color: "text.secondary",
  bgcolor: "action.hover",
  px: 0.75,
  py: 0.25,
  borderRadius: 0.75,
  flexShrink: 0,
  whiteSpace: "nowrap",
};

const ACTION_BTN_SX = {
  ...BTN_SX,
  borderColor: "divider",
  whiteSpace: "nowrap",
};

function ViewOnSourceButton({ url }) {
  if (!url) return null;
  return (
    <Button
      component="a"
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      size="small"
      variant="outlined"
      color="inherit"
      endIcon={<Iconify icon="solar:arrow-right-up-linear" width={12} />}
      sx={ACTION_BTN_SX}
    >
      View on source
    </Button>
  );
}

ViewOnSourceButton.propTypes = {
  url: PropTypes.string,
};

/**
 * Single environment card in the Environment Catalogue, in the drawer's
 * ready-environment card style. Each card exposes one main action chosen by
 * `entry.primary_action` (with backwards-compatible fallback when absent) and
 * surfaces live `entry.acquisition` state without blocking card clicks.
 */
const CatalogueCard = forwardRef(function CatalogueCard(
  {
    entry,
    highlighted = false,
    canEdit = true,
    isRequesting = false,
    onOpen,
    onRequestInterest,
  },
  ref,
) {
  const showSourceLine =
    entry.source_kind !== "futureagi" || entry.is_user_added;
  const sourceSubtitle = showSourceLine
    ? [entry.source_host || entry.source_label, entry.release_version]
        .filter(Boolean)
        .join(" · ")
    : "";
  const typeLabel =
    entry.agent_type_label ||
    labelForFilterValue("agent_type", entry.agent_type);
  const metaLine = formatCardMetaLine(entry);

  const primaryAction = resolvePrimaryAction(entry);
  const acquisition = entry.acquisition || null;
  const acquiringRunning = isAcquisitionRunning(acquisition);
  const acquiringFailedOrStale = isAcquisitionFailedOrStale(acquisition);
  const pausedBenchmarkImport = isAcquisitionPausedImport(acquisition);
  const isImportFlow =
    primaryAction === "import_benchmark" ||
    acquisition?.kind === "benchmark_import";
  const showFooter =
    primaryAction !== "use" || acquiringRunning || acquiringFailedOrStale;

  const openTargetTab = isImportFlow ? "import" : "start";

  const renderPrimaryFooterAction = () => {
    if (acquiringRunning) {
      const progressLabel =
        acquisition.state === "certifying" ? "Certifying…" : "Importing…";
      return (
        <>
          <Chip
            size="small"
            role="status"
            data-testid="card-acquisition-status"
            icon={<CircularProgress size={12} color="inherit" />}
            label={progressLabel}
            sx={{
              ...T12,
              fontWeight: 500,
              color: "status.info.fg",
              bgcolor: "status.info.bg",
              border: "1px solid",
              borderColor: "status.info.border",
              "& .MuiChip-icon": { ml: 0.75, mr: -0.25 },
            }}
          />
          <ViewOnSourceButton url={entry.source_url} />
        </>
      );
    }

    if (acquiringFailedOrStale) {
      const retryLabel = acquisition.stale
        ? "Taking longer · Retry"
        : "Import failed · Retry";
      return (
        <>
          <Button
            size="small"
            variant="outlined"
            color="error"
            data-testid="card-acquisition-retry"
            startIcon={<Iconify icon="solar:restart-linear" width={13} />}
            onClick={() => onOpen(entry, isImportFlow ? "import" : "world")}
            sx={BTN_SX}
          >
            {retryLabel}
          </Button>
          <ViewOnSourceButton url={entry.source_url} />
        </>
      );
    }

    switch (primaryAction) {
      case "import_benchmark":
        return (
          <>
            <Button
              size="small"
              variant="contained"
              color="primary"
              startIcon={<Iconify icon="solar:import-linear" width={13} />}
              onClick={() => onOpen(entry, "import")}
              sx={BTN_SX}
            >
              {pausedBenchmarkImport ? "Continue import" : "Import"}
            </Button>
            <ViewOnSourceButton url={entry.source_url} />
          </>
        );
      case "prepare":
        return (
          <>
            <Button
              size="small"
              variant="contained"
              color="primary"
              startIcon={<Iconify icon="solar:import-linear" width={13} />}
              onClick={() => onOpen(entry, "world")}
              sx={BTN_SX}
            >
              Import
            </Button>
            <ViewOnSourceButton url={entry.source_url} />
          </>
        );
      case "add":
        return (
          <>
            <Button
              size="small"
              variant="contained"
              color="primary"
              startIcon={<Iconify icon="solar:add-circle-linear" width={13} />}
              onClick={() => onOpen(entry, "world")}
              sx={BTN_SX}
            >
              Add to my environments
            </Button>
            <ViewOnSourceButton url={entry.source_url} />
          </>
        );
      case "byo_cli":
        return (
          <>
            <Button
              size="small"
              variant="outlined"
              color="warning"
              startIcon={<Iconify icon="solar:copy-linear" width={13} />}
              onClick={() => onOpen(entry, "world")}
              sx={BTN_SX}
            >
              Import with ALK
            </Button>
            <ViewOnSourceButton url={entry.source_url} />
          </>
        );
      case "use":
        return null;
      case "request":
      default:
        return (
          <>
            <ViewOnSourceButton url={entry.source_url} />
            <InterestAction
              entryKey={entry.entry_key}
              userRequested={Boolean(entry.user_requested)}
              interestCount={entry.interest_count || 0}
              canEdit={canEdit}
              isRequesting={isRequesting}
              onRequestInterest={onRequestInterest}
            />
          </>
        );
    }
  };

  return (
    <Box
      ref={ref}
      component="li"
      aria-label={entry.name}
      data-entry-key={entry.entry_key}
      data-primary-action={primaryAction}
      data-highlighted={highlighted ? "true" : undefined}
      sx={{
        ...PANEL_SX,
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        transition:
          "border-color .12s ease, box-shadow .12s ease, background-color .12s ease",
        ...(highlighted && {
          borderColor: "primary.main",
          boxShadow: (t) => `0 0 0 1px ${alpha(t.palette.primary.main, 0.35)}`,
        }),
        "&:hover": {
          borderColor: (t) =>
            highlighted
              ? t.palette.primary.main
              : alpha(t.palette.text.primary, 0.3),
          bgcolor: (t) => alpha(t.palette.text.primary, 0.02),
        },
      }}
    >
      <ButtonBase
        onClick={() => onOpen(entry, openTargetTab)}
        aria-label={`Open ${entry.name}`}
        sx={{
          p: 1.5,
          display: "flex",
          flexDirection: "column",
          alignItems: "stretch",
          textAlign: "left",
          flex: 1,
          borderRadius: "inherit",
          "&.Mui-focusVisible": focusRing,
        }}
      >
        <Stack
          component="span"
          direction="row"
          alignItems="center"
          spacing={1}
          minWidth={0}
        >
          <Typography
            component="span"
            noWrap
            sx={{
              ...T13,
              display: "block",
              fontWeight: 600,
              flex: 1,
              minWidth: 0,
            }}
          >
            {entry.name}
          </Typography>
          {typeLabel && (
            <Typography component="span" sx={TYPE_CHIP_SX}>
              {typeLabel}
            </Typography>
          )}
        </Stack>

        {sourceSubtitle && (
          <Typography
            component="span"
            noWrap
            sx={{ ...T12, display: "block", color: "text.tertiary", mt: 0.25 }}
          >
            {sourceSubtitle}
          </Typography>
        )}

        <Typography component="span" sx={{ ...CLAMP_SX, mb: 1.25 }}>
          {entry.tagline}
        </Typography>

        {entry.license_spdx && (
          <Box component="span" sx={{ display: "block", mb: 1 }}>
            <LicenseBadge
              spdx={entry.license_spdx}
              commercialUse={Boolean(entry.commercial_use)}
              attribution={entry.attribution}
            />
          </Box>
        )}

        <Box
          component="span"
          sx={{
            display: "block",
            mt: "auto",
            pt: 1.25,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            component="span"
            sx={{
              ...T12,
              display: "block",
              color: "text.secondary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            <Box component="span" data-support-status={entry.support_status}>
              {entry.support_label}
            </Box>
            {metaLine && (
              <>
                {" · "}
                <Box component="span">{metaLine}</Box>
              </>
            )}
          </Typography>
        </Box>
      </ButtonBase>

      {showFooter && (
        <Stack
          direction="row"
          alignItems="center"
          sx={{ px: 1.5, pb: 1.5, flexWrap: "wrap", gap: 0.75 }}
        >
          {renderPrimaryFooterAction()}
        </Stack>
      )}
    </Box>
  );
});

CatalogueCard.propTypes = {
  entry: PropTypes.shape({
    entry_key: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
    tagline: PropTypes.string,
    source_kind: PropTypes.string,
    source_label: PropTypes.string,
    source_host: PropTypes.string,
    source_url: PropTypes.string,
    agent_type: PropTypes.string,
    agent_type_label: PropTypes.string,
    support_status: PropTypes.string,
    support_label: PropTypes.string.isRequired,
    can_run: PropTypes.bool,
    can_prepare: PropTypes.bool,
    byo_only: PropTypes.bool,
    primary_action: PropTypes.oneOf([
      "use",
      "import_benchmark",
      "prepare",
      "add",
      "byo_cli",
      "request",
    ]),
    acquisition: PropTypes.shape({
      kind: PropTypes.string,
      id: PropTypes.string,
      state: PropTypes.string,
      started_at: PropTypes.string,
      error_code: PropTypes.string,
      error_message: PropTypes.string,
      stale: PropTypes.bool,
      poll_after_seconds: PropTypes.number,
    }),
    benchmark_id: PropTypes.string,
    tasks_count: PropTypes.number,
    splits: PropTypes.arrayOf(PropTypes.string),
    rl_access: PropTypes.string,
    rl_access_label: PropTypes.string,
    release_version: PropTypes.string,
    interest_count: PropTypes.number,
    user_requested: PropTypes.bool,
    is_user_added: PropTypes.bool,
    release: PropTypes.object,
    license_spdx: PropTypes.string,
    license_label: PropTypes.string,
    commercial_use: PropTypes.bool,
    backed_task_count: PropTypes.number,
    upstream_total_tasks: PropTypes.number,
    evaluation_only: PropTypes.bool,
    domain: PropTypes.string,
    module: PropTypes.string,
    attribution: PropTypes.string,
  }).isRequired,
  highlighted: PropTypes.bool,
  canEdit: PropTypes.bool,
  isRequesting: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
  onRequestInterest: PropTypes.func.isRequired,
};

export default CatalogueCard;
