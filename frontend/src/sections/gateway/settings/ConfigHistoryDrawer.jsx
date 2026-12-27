/* eslint-disable react/prop-types */
import React, { useState, useMemo, useId } from "react";
import {
  Alert,
  Stack,
  Drawer,
  IconButton,
  Typography,
  List,
  ListItem,
  Button,
  Box,
  Skeleton,
  DialogTitle,
  DialogContent,
  DialogActions,
  TextField,
  MenuItem,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { ClosableDialog } from "src/components/custom-dialog";
import { useQueryClient } from "@tanstack/react-query";
import {
  useOrgConfigHistory,
  useActivateOrgConfig,
} from "../providers/hooks/useOrgConfig";
import { refreshGatewayConfig } from "../providers/hooks/useGatewayConfig";
import {
  ORG_CONFIG_HISTORY_QUERY_KEY,
  reportConfigWarnings,
} from "../hooks/useConfigPatch";
import ConfigDiffView from "./ConfigDiffView";
import ConfirmDialog from "../components/ConfirmDialog";
import EventTime from "../components/EventTime";
import EmptyState from "src/components/empty-state";
import StatusBadge from "src/components/status-badge";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
import {
  smallFieldSx,
  transparentBackdropModalProps,
} from "../components/frame/fieldRow";
import { CopyButton, Glyph } from "./ui";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { maskSecrets } from "./maskSecrets";
import { readPolicy } from "../budgets/admission/admissionPolicy";
import { RESTORE_STOPS_CAPS_MESSAGE } from "../budgets/admission/capsWording";
import { GATEWAY_MONO } from "../utils/fonts";

// The restore confirm asks in its title; its body is the one consequence.
const RESTORE_WITH_CAPS_OFF =
  "This version has daily caps on, which this release can't turn on, so it is restored with daily caps off.";

function VersionConfigContents({ config }) {
  const [section, setSection] = useState("");
  const [search, setSearch] = useState("");
  // Mask the entire response before searching, displaying or copying it.
  const masked = useMemo(() => maskSecrets(config), [config]);
  const fields = Object.keys(masked).sort();
  const needle = search.trim().toLowerCase();
  const shown = Object.fromEntries(
    Object.entries(masked).filter(
      ([key, value]) =>
        (!section || key === section) &&
        (!needle ||
          `${key} ${JSON.stringify(value)}`.toLowerCase().includes(needle)),
    ),
  );
  const json = JSON.stringify(shown, null, 2);
  return (
    <Stack spacing={2} sx={{ pt: 1 }}>
      <Typography variant="body2" color="text.secondary">
        Read-only returned configuration. Credential fields are masked in both
        this view and copied JSON.
      </Typography>
      <TextField
        select
        size="small"
        label="Section or field"
        value={section}
        onChange={(event) => setSection(event.target.value)}
      >
        <MenuItem value="">All returned fields</MenuItem>
        {fields.map((field) => (
          <MenuItem key={field} value={field}>
            {field}
          </MenuItem>
        ))}
      </TextField>
      <TextField
        size="small"
        label="Search returned configuration"
        value={search}
        onChange={(event) => setSearch(event.target.value)}
      />
      <Stack direction="row" alignItems="center" justifyContent="space-between">
        <Typography variant="body2">
          {Object.keys(shown).length} returned fields shown
        </Typography>
        <CopyButton text={json} label="Copy shown JSON" />
      </Stack>
      {Object.keys(shown).length === 0 ? (
        <Typography variant="body2">
          No matching fields in this view.
        </Typography>
      ) : (
        <Box
          component="pre"
          data-testid="history-config-json"
          sx={{
            m: 0,
            bgcolor: "action.hover",
            borderRadius: 1,
            p: 2,
            typography: "code_md",
            fontFamily: GATEWAY_MONO,
            whiteSpace: "pre-wrap",
            overflowWrap: "anywhere",
            maxHeight: 400,
            overflow: "auto",
          }}
        >
          {json}
        </Box>
      )}
    </Stack>
  );
}

// Below sm the per-version View and Activate controls are 44px touch
// targets; from sm up they keep the compact small-button size.
const PHONE_TOUCH_SX = (theme) => ({
  [theme.breakpoints.down("sm")]: { minHeight: 44 },
});

// `activeConfig` is the active config as the settings page last read it. It is
// needed after a rollback, when no version loaded here is the active one.
// Only Owners and Admins, who read the member list, get names from the server.
const UNNAMED_PERSON = "a colleague";

const ConfigHistoryDrawer = ({ open, onClose, onActivated, activeConfig }) => {
  const queryClient = useQueryClient();
  const {
    data: history,
    dataUpdatedAt,
    isLoading,
    isPending,
    isFetching,
    isError,
    error,
    refetch,
    hasNextPage,
    fetchNextPage,
    isFetchingNextPage,
    isFetchNextPageError,
  } = useOrgConfigHistory();
  const readFailed = (isError || Boolean(error)) && !isFetchNextPageError;
  const hasHistory = Array.isArray(history);
  const loading = isLoading || isPending || (!hasHistory && !readFailed);
  const activateMutation = useActivateOrgConfig();
  // Activating a version pushes it: Owner or Admin only (useGatewayAdmin).
  const { canEdit } = useGatewayAdmin();
  const [viewConfig, setViewConfig] = useState(null);
  // The version whose Activate was clicked: its diff is shown first.
  const [pendingVersion, setPendingVersion] = useState(null);
  // The version activated here, until the list is read again.
  const [activated, setActivated] = useState(null);

  const versions = useMemo(() => {
    if (!history) return [];
    const arr = Array.isArray(history) ? history : [];
    return [...arr].sort((a, b) => (b.version || 0) - (a.version || 0));
  }, [history]);

  // Two loaded pages can each have an active version when it changed between
  // their reads. The older versions were read last.
  const listedActive = versions.filter((cfg) => cfg.is_active).at(-1);
  const activeVersion =
    (activated?.readAt === dataUpdatedAt && activated?.config) ||
    listedActive ||
    activeConfig ||
    null;
  const isActive = (cfg) => cfg.id === activeVersion?.id;
  const activeIsOlder =
    versions.length > 0 && activeVersion?.version < versions.at(-1).version;
  // Daily caps can't be turned on in this release: over caps off, a version
  // with caps on is restored with caps off (the server saves it as a new
  // version), by the person's explicit choice here.
  const capsOn = (cfg) => Boolean(cfg) && readPolicy(cfg).enabled;
  const restoresCapsOff =
    Boolean(pendingVersion) && capsOn(pendingVersion) && !capsOn(activeVersion);
  const stopsCaps =
    Boolean(pendingVersion) && !capsOn(pendingVersion) && capsOn(activeVersion);

  // useActivateOrgConfig re-reads the org config and its history; the gateway
  // config it pushed is re-read here.
  const handleConfirmActivate = () => {
    activateMutation.mutate(pendingVersion.id, {
      onSuccess: (result) => {
        setPendingVersion(null);
        setActivated({
          config: result,
          readAt: queryClient.getQueryState([ORG_CONFIG_HISTORY_QUERY_KEY])
            ?.dataUpdatedAt,
        });
        onActivated?.(result);
        reportConfigWarnings(result?.warnings);
        return refreshGatewayConfig(queryClient);
      },
    });
  };

  const covered = useDrawerCovered(open);
  const titleId = useId();

  return (
    <>
      <Drawer
        open={open}
        onClose={onClose}
        anchor="right"
        sx={coveredDrawerSx(covered)}
        ModalProps={transparentBackdropModalProps}
        PaperProps={{
          role: "dialog",
          "aria-labelledby": titleId,
          sx: {
            width: { xs: "100%", sm: 480 },
            maxWidth: "100%",
            display: "flex",
            flexDirection: "column",
            backgroundColor: "background.paper",
            ...smallFieldSx,
          },
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          sx={{ px: 2, py: 1.5, borderBottom: 1, borderColor: "divider" }}
        >
          <Typography
            id={titleId}
            component="h2"
            typography="m3"
            fontWeight="fontWeightMedium"
          >
            Config history
          </Typography>
          <IconButton aria-label="Close" size="small" onClick={onClose}>
            <Glyph name="close" />
          </IconButton>
        </Stack>
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2 }}>
          {readFailed && (
            <Alert
              severity="warning"
              sx={{ mb: 2 }}
              action={
                <Button
                  variant="outlined"
                  size="small"
                  onClick={() => refetch()}
                  disabled={isFetching}
                >
                  Try again
                </Button>
              }
            >
              Could not load history.
              {hasHistory &&
                " Showing the last loaded versions; this history may be stale."}
            </Alert>
          )}
          {activeIsOlder && (
            <Typography
              typography="s1"
              color="text.secondary"
              sx={{ px: 1.5, pb: 1 }}
            >
              v{activeVersion.version} is active. It is older than the versions
              shown here.
            </Typography>
          )}
          {loading && !hasHistory ? (
            <Stack spacing={1} role="status" aria-label="Loading history">
              {[...Array(5)].map((_, i) => (
                <Skeleton key={i} variant="rounded" height={48} />
              ))}
            </Stack>
          ) : versions.length === 0 && hasHistory && !readFailed && !loading ? (
            <EmptyState
              variant="no-results"
              icon="solar:history-linear"
              title="No config history yet"
            />
          ) : (
            <List disablePadding>
              {versions.map((cfg) => (
                <ListItem
                  key={cfg.id}
                  sx={{
                    borderBottom: 1,
                    borderColor: "border.subtle",
                    py: 1,
                    px: 1.5,
                    flexDirection: "column",
                    alignItems: "flex-start",
                  }}
                >
                  <Stack
                    direction="row"
                    justifyContent="space-between"
                    width="100%"
                    alignItems="center"
                  >
                    <Stack direction="row" spacing={1} alignItems="center">
                      <Typography typography="s1" fontWeight={500}>
                        v{cfg.version}
                      </Typography>
                      {isActive(cfg) && (
                        <StatusBadge status="active" size="sm" />
                      )}
                    </Stack>
                    <Typography variant="caption" color="text.secondary">
                      {cfg.created_at ? (
                        <EventTime value={cfg.created_at} fallback="" />
                      ) : (
                        ""
                      )}
                    </Typography>
                  </Stack>
                  {cfg.change_description && (
                    <Typography
                      variant="caption"
                      color="text.tertiary"
                      sx={{ mt: 0.25 }}
                    >
                      {cfg.change_description}
                    </Typography>
                  )}
                  {(cfg.created_by_name || cfg.created_by) && (
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      sx={{ mt: 0.25 }}
                    >
                      Saved by {cfg.created_by_name || UNNAMED_PERSON}
                    </Typography>
                  )}
                  {/* Going back to a version saves no new one. */}
                  {cfg.last_activation && (
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      sx={{ mt: 0.25 }}
                    >
                      Put back into use{" "}
                      <EventTime value={cfg.last_activation.at} fallback="" />
                      {` by ${cfg.last_activation.by || UNNAMED_PERSON}`}
                      {cfg.last_activation.from_version
                        ? `, after v${cfg.last_activation.from_version}`
                        : ""}
                    </Typography>
                  )}
                  {/* Nor does a guardrail policy that changes the one in use. */}
                  {cfg.last_guardrail_change && (
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      sx={{ mt: 0.25 }}
                    >
                      Guardrails changed{" "}
                      <EventTime
                        value={cfg.last_guardrail_change.at}
                        fallback=""
                      />
                      {` by ${cfg.last_guardrail_change.by || UNNAMED_PERSON}`}
                    </Typography>
                  )}
                  <Stack direction="row" spacing={1} sx={{ mt: 0.5 }}>
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={() => setViewConfig(cfg)}
                      sx={PHONE_TOUCH_SX}
                    >
                      View
                    </Button>
                    {!isActive(cfg) && (
                      <GatewayAdminOnly allowed={canEdit}>
                        <Button
                          size="small"
                          variant="outlined"
                          onClick={() => setPendingVersion(cfg)}
                          disabled={activateMutation.isPending || !canEdit}
                          sx={PHONE_TOUCH_SX}
                        >
                          Activate
                        </Button>
                      </GatewayAdminOnly>
                    )}
                  </Stack>
                </ListItem>
              ))}
            </List>
          )}
          {versions.length > 0 && (
            <Box sx={{ pt: 2, textAlign: "center" }}>
              {isFetchNextPageError ? (
                <Alert
                  severity="warning"
                  sx={{ textAlign: "left" }}
                  action={
                    <Button
                      variant="outlined"
                      size="small"
                      onClick={() => fetchNextPage()}
                      disabled={isFetching}
                    >
                      Try again
                    </Button>
                  }
                >
                  Could not load older versions.
                </Alert>
              ) : hasNextPage ? (
                <LoadingButton
                  variant="outlined"
                  size="small"
                  onClick={() => fetchNextPage()}
                  loading={isFetchingNextPage}
                  // A page asked for during a refresh would cancel it.
                  disabled={isFetching}
                  sx={PHONE_TOUCH_SX}
                >
                  Load older versions
                </LoadingButton>
              ) : (
                <Typography variant="caption" color="text.secondary">
                  No older versions
                </Typography>
              )}
            </Box>
          )}
        </Box>
      </Drawer>

      <ConfigDiffView
        open={Boolean(pendingVersion) && !restoresCapsOff}
        target={pendingVersion}
        active={activeVersion}
        notice={stopsCaps ? RESTORE_STOPS_CAPS_MESSAGE : null}
        onConfirm={handleConfirmActivate}
        onCancel={() => setPendingVersion(null)}
        isActivating={activateMutation.isPending}
      />

      <ConfirmDialog
        open={restoresCapsOff}
        onClose={() => setPendingVersion(null)}
        onConfirm={handleConfirmActivate}
        isLoading={activateMutation.isPending}
        title={`Restore version ${pendingVersion?.version ?? ""}?`}
        message={RESTORE_WITH_CAPS_OFF}
        confirmLabel="Restore with caps off"
        confirmColor="primary"
      />

      {/* View config dialog */}
      <ClosableDialog
        open={Boolean(viewConfig)}
        onClose={() => setViewConfig(null)}
        closeLabel="Close dialog"
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 720 } }}
        fullWidth
      >
        <DialogTitle>Config v{viewConfig?.version}</DialogTitle>
        <DialogContent>
          {viewConfig && (
            <VersionConfigContents key={viewConfig.id} config={viewConfig} />
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setViewConfig(null)}>Close</Button>
        </DialogActions>
      </ClosableDialog>
    </>
  );
};

export default ConfigHistoryDrawer;
