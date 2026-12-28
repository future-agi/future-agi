import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Link,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { ENV_HUB_ENTRY_STATUS } from "src/api/env-hub/moderation";
import SideDrawer from "../components/SideDrawer";
import { T12, T13, T14, focusRing } from "../buildDrawer/drawerStyles";
import { readyEnvironmentFrom } from "../buildDrawer/readyEnvironments";
import ReadyEnvironmentPanel from "../buildDrawer/starts/ReadyEnvironmentPanel";
import { StartCard } from "../buildDrawer/starts/startBits";
import { worldItem } from "../buildDrawer/starts/startItems";
import ForkAction from "../hub/ForkAction";
import ModerateDialog from "../hub/ModerateDialog";
import ReportDialog from "../hub/ReportDialog";
import InterestAction from "./InterestAction";
import LicenseBadge, { formatBackedTaskCount } from "./LicenseBadge";
import ReleasePublishingPanel from "./ReleasePublishingPanel";
import SupportTag from "./SupportTag";
import {
  EVAL_ONLY_TIP,
  formatCardMetaLine,
  formatSplitLabel,
} from "./catalogueParams";

const ENTRY_DRAWER_WIDTH = { xs: "100vw", md: 760 };

const LINK_OUT_SX = {
  ...T13,
  display: "inline-flex",
  alignItems: "center",
  gap: 0.5,
};

const HEADER_SX = {
  px: 2.5,
  py: 1.75,
  borderBottom: "1px solid",
  borderColor: "divider",
  flexShrink: 0,
};

const HEADER_METADATA_KEY = Object.freeze({
  AGENT_TYPE: "agent_type",
  CATEGORY: "category",
  LICENCE: "licence",
});

const HEADER_METADATA_LABEL = Object.freeze({
  [HEADER_METADATA_KEY.AGENT_TYPE]: "Agent type",
  [HEADER_METADATA_KEY.CATEGORY]: "Category",
  [HEADER_METADATA_KEY.LICENCE]: "Licence",
});

const HEADER_METADATA_BADGE_SX = {
  ...T12,
  display: "inline-block",
  maxWidth: "100%",
  border: "1px solid",
  borderColor: "divider",
  bgcolor: "action.hover",
  borderRadius: 0.75,
  px: 1,
  py: 0.25,
};

const trimmedText = (value) => (typeof value === "string" ? value.trim() : "");

const buildHeaderMetadataItems = (entry) => {
  if (!entry) return [];
  const agentType = trimmedText(entry.agent_type_label);
  const category = trimmedText(entry.category_label);
  const licenseSpdx = trimmedText(entry.license_spdx);
  const licenseNotice = trimmedText(entry.license_notice);
  const items = [];
  if (agentType) {
    items.push({
      key: HEADER_METADATA_KEY.AGENT_TYPE,
      label: HEADER_METADATA_LABEL[HEADER_METADATA_KEY.AGENT_TYPE],
      value: agentType,
      tooltip: "",
    });
  }
  if (category) {
    items.push({
      key: HEADER_METADATA_KEY.CATEGORY,
      label: HEADER_METADATA_LABEL[HEADER_METADATA_KEY.CATEGORY],
      value: category,
      tooltip: "",
    });
  }
  if (licenseSpdx) {
    items.push({
      key: HEADER_METADATA_KEY.LICENCE,
      label: HEADER_METADATA_LABEL[HEADER_METADATA_KEY.LICENCE],
      value: licenseSpdx,
      tooltip: licenseNotice,
    });
  }
  return items;
};

function HeaderMetadataBadge({ metadataKey, label, value, tooltip = "" }) {
  const badge = (
    <Box
      component="span"
      data-metadata-key={metadataKey}
      tabIndex={tooltip ? 0 : undefined}
      sx={HEADER_METADATA_BADGE_SX}
    >
      <Box component="span" sx={{ color: "text.secondary" }}>
        {`${label}: `}
      </Box>
      <Box
        component="span"
        sx={{
          color: "text.primary",
          fontWeight: 500,
          overflowWrap: "anywhere",
        }}
      >
        {value}
      </Box>
    </Box>
  );

  if (!tooltip) return badge;
  return (
    <Tooltip arrow describeChild title={tooltip}>
      {badge}
    </Tooltip>
  );
}

HeaderMetadataBadge.propTypes = {
  metadataKey: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  tooltip: PropTypes.string,
};

function DetailRow({ label, children }) {
  return (
    <Stack
      direction="row"
      spacing={2}
      sx={{
        px: 2,
        py: 1.25,
        borderTop: "1px solid",
        borderColor: "divider",
        "&:first-of-type": { borderTop: "none" },
      }}
    >
      <Typography
        sx={{ ...T13, color: "text.secondary", width: 120, flexShrink: 0 }}
      >
        {label}
      </Typography>
      <Box sx={{ ...T13, minWidth: 0, flex: 1 }}>{children}</Box>
    </Stack>
  );
}

DetailRow.propTypes = {
  label: PropTypes.string.isRequired,
  children: PropTypes.node,
};

const formatTasksAndSplits = (entry) => {
  const parts = [];
  const backedSummary = formatBackedTaskCount(
    entry.backed_task_count,
    entry.upstream_total_tasks,
  );
  if (backedSummary) {
    parts.push(backedSummary);
  } else if (typeof entry.tasks_count === "number") {
    parts.push(
      `${entry.tasks_count} ${entry.tasks_count === 1 ? "task" : "tasks"}`,
    );
  }
  const splitCounts = entry.split_counts || {};
  const splitEntries = Object.entries(splitCounts).filter(
    ([, count]) => typeof count === "number",
  );
  if (splitEntries.length > 0) {
    parts.push(
      splitEntries
        .map(([name, count]) => `${formatSplitLabel(name)} (${count})`)
        .join(" · "),
    );
  } else if (Array.isArray(entry.splits) && entry.splits.length > 0) {
    parts.push(entry.splits.map(formatSplitLabel).join(" / "));
  }
  return parts.length > 0 ? parts.join(" · ") : "Not read yet";
};

/**
 * Right-side detail drawer for a catalogue entry.
 * Reuses ReadyEnvironmentPanel directly when backed by a sealed HarnessEnvironmentRelease;
 * otherwise shows honest status, verified facts only (never claiming unread details),
 * and source / demand actions.
 */
export default function CatalogueEntryDrawer({
  entry,
  initialTab = "world",
  onClose,
  onRequestInterest,
  requestingKey = null,
  canEdit = true,
  canPublish = false,
  privateRegistryEnabled = false,
  communityHubEnabled = false,
  onForked = null,
  onModerated = null,
  onViewOrganizationCatalogue = null,
}) {
  const [busy, setBusy] = useState(false);
  const [reportOpen, setReportOpen] = useState(false);
  const [moderateOpen, setModerateOpen] = useState(false);
  const [installChoice, setInstallChoice] = useState({
    entryKey: null,
    install: null,
  });

  const entryKey = entry?.entry_key || "";
  useEffect(() => {
    setReportOpen(false);
    setModerateOpen(false);
  }, [entryKey]);

  const selectedInstall =
    installChoice.entryKey === entry?.entry_key ? installChoice.install : null;
  const activeRelease = selectedInstall?.release || entry?.release || null;
  const world = useMemo(() => {
    if (!activeRelease) return null;
    const runnable = selectedInstall
      ? selectedInstall.can_run !== false
      : Boolean(entry?.can_run);
    if (!runnable) return null;
    return readyEnvironmentFrom(activeRelease, {
      versionNumber: selectedInstall?.version ?? null,
    });
  }, [activeRelease, entry?.can_run, selectedInstall]);
  const panelTab =
    selectedInstall != null
      ? "start"
      : initialTab === "use"
        ? "start"
        : initialTab || "world";

  const handleClose = () => {
    if (busy) return;
    onClose();
  };

  const evalOnlyLabel =
    entry?.rl_access === "eval_only" ? entry.rl_access_label : null;
  const subtitle = entry
    ? [
        entry.source_host || entry.source_label,
        entry.release_version,
        formatCardMetaLine(
          evalOnlyLabel ? { ...entry, rl_access_label: null } : entry,
        ),
      ]
        .filter(Boolean)
        .join(" · ")
    : "";

  const isRequesting = Boolean(entry && requestingKey === entry.entry_key);
  const statusNote =
    entry?.support_note ||
    "This environment cannot run here yet. Let us know if you need an adapter verified.";
  const licenseSpdx = trimmedText(entry?.license_spdx);
  const licenseNotice = trimmedText(entry?.license_notice);
  const headerMetadataItems = buildHeaderMetadataItems(entry);
  const hasHubRef = Boolean(entry?.hub_handle && entry?.hub_name);
  const canReportEntry = Boolean(
    communityHubEnabled && entry?.can_report && hasHubRef,
  );
  const canModerateEntry = Boolean(
    communityHubEnabled && entry?.can_moderate && hasHubRef,
  );

  return (
    <SideDrawer
      open={Boolean(entry)}
      onClose={handleClose}
      width={ENTRY_DRAWER_WIDTH}
      hideClose
    >
      {entry && (
        <Box
          data-catalogue-surface="entry-drawer"
          sx={{
            height: "100%",
            display: "flex",
            flexDirection: "column",
            minHeight: 0,
          }}
        >
          <Box sx={HEADER_SX}>
            <Stack direction="row" alignItems="center" spacing={1.5}>
              <Box flex={1} minWidth={0}>
                <Stack
                  direction="row"
                  alignItems="center"
                  flexWrap="wrap"
                  useFlexGap
                  spacing={1}
                  rowGap={0.5}
                  minWidth={0}
                >
                  <Typography
                    sx={{ ...T14, fontWeight: 600, overflowWrap: "anywhere" }}
                  >
                    {entry.name}
                  </Typography>
                  <SupportTag
                    status={entry.support_status}
                    label={entry.support_label}
                  />
                  {entry.license_spdx && (
                    <LicenseBadge
                      spdx={entry.license_spdx}
                      commercialUse={Boolean(entry.commercial_use)}
                      attribution={entry.attribution}
                    />
                  )}
                </Stack>
                {(subtitle || evalOnlyLabel) && (
                  <Stack
                    direction="row"
                    sx={{ color: "text.secondary", mt: 0.25 }}
                  >
                    <Typography
                      noWrap
                      sx={{
                        ...T12,
                        minWidth: 0,
                        fontVariantNumeric: "tabular-nums",
                      }}
                    >
                      {subtitle}
                    </Typography>
                    {evalOnlyLabel && (
                      <Typography
                        sx={{ ...T12, flexShrink: 0, whiteSpace: "pre" }}
                      >
                        {subtitle && " · "}
                        <Tooltip arrow describeChild title={EVAL_ONLY_TIP}>
                          <Box
                            component="span"
                            tabIndex={0}
                            sx={{
                              cursor: "help",
                              borderRadius: 0.5,
                              textDecoration: "underline dotted",
                              textUnderlineOffset: "3px",
                              "&:focus-visible": (t) => ({
                                ...focusRing(t),
                                outlineOffset: 0,
                              }),
                            }}
                          >
                            {evalOnlyLabel}
                          </Box>
                        </Tooltip>
                      </Typography>
                    )}
                  </Stack>
                )}
              </Box>
              <IconButton
                aria-label="Close"
                size="small"
                disabled={busy}
                onClick={handleClose}
                sx={{ color: "text.secondary", flexShrink: 0 }}
              >
                <Iconify icon="solar:close-linear" width={16} />
              </IconButton>
            </Stack>
            {headerMetadataItems.length > 0 && (
              <Stack
                data-testid="entry-drawer-metadata"
                direction="row"
                flexWrap="wrap"
                useFlexGap
                spacing={0.75}
                sx={{ mt: 1 }}
              >
                {headerMetadataItems.map((item) => (
                  <HeaderMetadataBadge
                    key={item.key}
                    metadataKey={item.key}
                    label={item.label}
                    value={item.value}
                    tooltip={item.tooltip}
                  />
                ))}
              </Stack>
            )}
          </Box>

          <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", px: 2.5, py: 2 }}>
            {entry.release && !entry.release.system && (
              <Box
                sx={{
                  mb: 2,
                  pb: 2,
                  borderBottom: "1px solid",
                  borderColor: "divider",
                }}
              >
                <ReleasePublishingPanel
                  release={entry.release}
                  activeReleaseId={world?.id || null}
                  onUseInstall={(install) =>
                    setInstallChoice({ entryKey: entry.entry_key, install })
                  }
                  canEdit={canEdit}
                  canPublish={canPublish}
                />
              </Box>
            )}
            {privateRegistryEnabled &&
              entry.can_fork &&
              entry.hub_handle &&
              entry.hub_name && (
                <Box
                  sx={{
                    mb: 2,
                    pb: 2,
                    borderBottom: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  <ForkAction
                    entry={entry}
                    privateRegistryEnabled={privateRegistryEnabled}
                    canEdit={canEdit}
                    onForked={onForked}
                    onViewOrganizationCatalogue={onViewOrganizationCatalogue}
                  />
                </Box>
              )}
            {(canReportEntry || canModerateEntry) && (
              <Stack
                data-testid="entry-drawer-community-actions"
                direction="row"
                spacing={1}
                alignItems="center"
                justifyContent="flex-end"
                flexWrap="wrap"
                useFlexGap
                sx={{
                  mb: 2,
                  pb: 2,
                  borderBottom: "1px solid",
                  borderColor: "divider",
                }}
              >
                {canReportEntry && (
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    data-testid="report-open-button"
                    startIcon={<Iconify icon="solar:flag-linear" width={14} />}
                    onClick={() => setReportOpen(true)}
                    sx={{ borderColor: "divider" }}
                  >
                    Report environment
                  </Button>
                )}
                {canModerateEntry && (
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    data-testid="moderate-open-button"
                    startIcon={
                      <Iconify icon="solar:shield-warning-linear" width={14} />
                    }
                    onClick={() => setModerateOpen(true)}
                    sx={{ borderColor: "divider" }}
                  >
                    Moderate
                  </Button>
                )}
              </Stack>
            )}
            {world ? (
              <ReadyEnvironmentPanel
                key={`${entry.entry_key}:${world.id}:${panelTab}`}
                item={worldItem(world, panelTab)}
                onBusyChange={setBusy}
                onOtherWorld={handleClose}
              />
            ) : (
              <Stack spacing={2}>
                <Alert severity="info" sx={{ ...T12 }}>
                  {statusNote}
                </Alert>

                {(entry.description || entry.tagline) && (
                  <Typography sx={{ ...T13, color: "text.primary" }}>
                    {entry.description || entry.tagline}
                  </Typography>
                )}

                <StartCard title="Environment details">
                  <DetailRow label="Source">
                    <Stack
                      direction="row"
                      alignItems="center"
                      spacing={1}
                      flexWrap="wrap"
                    >
                      <span>
                        {[entry.source_label, entry.source_host]
                          .filter(Boolean)
                          .filter(
                            (value, index, list) =>
                              list.indexOf(value) === index,
                          )
                          .join(" · ")}
                      </span>
                      {entry.source_url && (
                        <Link
                          href={entry.source_url}
                          target="_blank"
                          rel="noopener noreferrer"
                          underline="always"
                          sx={LINK_OUT_SX}
                        >
                          View on source
                          <Iconify
                            icon="solar:arrow-right-up-linear"
                            width={12}
                          />
                        </Link>
                      )}
                    </Stack>
                  </DetailRow>
                  <DetailRow label="Support">{entry.support_label}</DetailRow>
                  {entry.license_spdx && (
                    <DetailRow label="License">
                      <LicenseBadge
                        spdx={entry.license_spdx}
                        commercialUse={Boolean(entry.commercial_use)}
                        attribution={entry.attribution}
                      />
                    </DetailRow>
                  )}
                  {entry.rl_access_label && (
                    <DetailRow label="RL access">
                      {entry.rl_access_label}
                    </DetailRow>
                  )}
                  <DetailRow label="Tasks & splits">
                    <Box
                      component="span"
                      sx={{ fontVariantNumeric: "tabular-nums" }}
                    >
                      {formatTasksAndSplits(entry)}
                    </Box>
                  </DetailRow>
                  {entry.agent_type_label && (
                    <DetailRow
                      label={
                        HEADER_METADATA_LABEL[HEADER_METADATA_KEY.AGENT_TYPE]
                      }
                    >
                      {entry.agent_type_label}
                    </DetailRow>
                  )}
                  {entry.task_type_label && (
                    <DetailRow label="Task type">
                      {entry.task_type_label}
                    </DetailRow>
                  )}
                  {entry.category_label && (
                    <DetailRow
                      label={
                        HEADER_METADATA_LABEL[HEADER_METADATA_KEY.CATEGORY]
                      }
                    >
                      {entry.category_label}
                    </DetailRow>
                  )}
                  {licenseSpdx && (
                    <DetailRow
                      label={HEADER_METADATA_LABEL[HEADER_METADATA_KEY.LICENCE]}
                    >
                      <Box>{licenseSpdx}</Box>
                      {licenseNotice && (
                        <Typography
                          sx={{ ...T12, color: "text.secondary", mt: 0.25 }}
                        >
                          {licenseNotice}
                        </Typography>
                      )}
                    </DetailRow>
                  )}
                  {entry.release_version && (
                    <DetailRow label="Release">
                      {[
                        entry.release_version,
                        entry.release_status_label || entry.release_status,
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </DetailRow>
                  )}
                </StartCard>

                <Stack
                  direction="row"
                  spacing={1}
                  alignItems="center"
                  justifyContent="flex-end"
                  flexWrap="wrap"
                  useFlexGap
                >
                  {entry.source_url && (
                    <Link
                      href={entry.source_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      underline="always"
                      sx={LINK_OUT_SX}
                    >
                      View on source
                      <Iconify icon="solar:arrow-right-up-linear" width={12} />
                    </Link>
                  )}
                  <InterestAction
                    entryKey={entry.entry_key}
                    userRequested={Boolean(entry.user_requested)}
                    interestCount={entry.interest_count || 0}
                    canEdit={canEdit}
                    isRequesting={isRequesting}
                    variant="contained"
                    color="primary"
                    onRequestInterest={onRequestInterest}
                  />
                </Stack>
              </Stack>
            )}
          </Box>
        </Box>
      )}
      {canReportEntry && (
        <ReportDialog
          open={reportOpen}
          onClose={() => setReportOpen(false)}
          handle={entry.hub_handle}
          name={entry.hub_name}
          entryRef={entry.hub_ref || `@${entry.hub_handle}/${entry.hub_name}`}
          title={entry.name}
        />
      )}

      {canModerateEntry && (
        <ModerateDialog
          open={moderateOpen}
          onClose={() => setModerateOpen(false)}
          handle={entry.hub_handle}
          name={entry.hub_name}
          entryRef={entry.hub_ref || `@${entry.hub_handle}/${entry.hub_name}`}
          title={entry.name}
          entryStatus={entry.entry_status || ENV_HUB_ENTRY_STATUS.LISTED}
          onModerated={onModerated}
        />
      )}
    </SideDrawer>
  );
}

CatalogueEntryDrawer.propTypes = {
  entry: PropTypes.object,
  initialTab: PropTypes.oneOf(["world", "start", "customize"]),
  onClose: PropTypes.func.isRequired,
  onRequestInterest: PropTypes.func.isRequired,
  requestingKey: PropTypes.string,
  canEdit: PropTypes.bool,
  canPublish: PropTypes.bool,
  privateRegistryEnabled: PropTypes.bool,
  communityHubEnabled: PropTypes.bool,
  onForked: PropTypes.func,
  onModerated: PropTypes.func,
  onViewOrganizationCatalogue: PropTypes.func,
};
