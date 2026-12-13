import React, { useCallback, useMemo, useState } from "react";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import IconButton from "@mui/material/IconButton";
import Link from "@mui/material/Link";
import ListItemIcon from "@mui/material/ListItemIcon";
import ListItemText from "@mui/material/ListItemText";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import Skeleton from "@mui/material/Skeleton";
import Tab from "@mui/material/Tab";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { Navigate, useLocation, useNavigate, useParams } from "react-router-dom";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import { CustomTabs } from "src/components/tabs/tabs";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import { GatewayEmptyState, GatewayPageFrame } from "../components/frame";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { useGatewayContext } from "../context/useGatewayContext";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import AddProviderDialog from "./AddProviderDialog";
import ByokOverviewStrip from "./ByokOverviewStrip";
import CacheStatusView from "./CacheStatusView";
import ProviderList from "./ProviderList";
import RoutingConfigView from "./RoutingConfigView";
import {
  useGatewayConfig,
  useProviderHealth,
  useReloadConfig,
} from "./hooks/useGatewayConfig";
import { useOrgConfig } from "./hooks/useOrgConfig";
import { buildProviderRows } from "./provider-rows";
import DuplicateModelNotice from "../models/duplicateModels";
import CreditBalanceChip from "./ui/CreditBalanceChip";
import {
  CACHE_OFF_LINE,
  providerTabIndex,
  providerTabsFor,
} from "./providerTabs";
import { sectionEnforcement } from "../settings/sectionEnforcement";
import FaIcon from "./ui/FaIcon";
import Stack from "@mui/material/Stack";

// The API's error text (Django answers { result: "..." }) or axios's.
function readError(error) {
  if (typeof error?.result === "string") return error.result;
  return error?.message || "";
}

// Providers & keys > Providers: the org's own provider keys (BYOK) and how
// the gateway reaches each one, on the gateway page frame. Adding, editing
// and removing a provider, the routing and cache writes, and Reload config
// (as on Gateway settings) act on the org's gateway config: Owner or Admin
// only (useGatewayAdmin, the backend's is_gateway_admin). Everyone sees the
// controls; for a Member or a Viewer they are disabled and say why. Every
// read stays open.
export default function ProviderManagementSection() {
  const { canEdit } = useGatewayAdmin();
  const { tab: tabSlug } = useParams();
  const location = useLocation();
  const navigate = useNavigate();
  const [addOpen, setAddOpen] = useState(false);
  const [addPreset, setAddPreset] = useState("openai");
  const [quickEditProvider, setQuickEditProvider] = useState(null);
  const [moreAnchorEl, setMoreAnchorEl] = useState(null);

  const searchTab = new URLSearchParams(location.search).get("tab");
  const redirectToAccounts =
    tabSlug === "account-pools" || searchTab === "account-pools";

  const {
    gatewayId,
    isLoading: gatewayLoading,
    managedOffered,
  } = useGatewayContext();
  // The page shows its own error state for this read, so no app-wide toast.
  const configQuery = useGatewayConfig(gatewayId, {
    meta: { errorHandled: true },
  });
  const orgConfigQuery = useOrgConfig();
  const healthQuery = useProviderHealth(gatewayId);
  const statsFailed = healthQuery.isError || Boolean(healthQuery.error);
  const statsPending =
    healthQuery.isLoading ||
    healthQuery.isPending ||
    healthQuery.isPlaceholderData ||
    !healthQuery.data;
  // Keep saved connections editable, but never present cached health as current
  // after a failed refresh, or turn an unread measurement into zero traffic.
  const currentHealth =
    statsFailed || statsPending ? undefined : healthQuery.data;
  const reload = useReloadConfig();

  const config = configQuery.data;
  // The Add picker needs saved settings, not just names, to turn a connected
  // preset into an explicit edit rather than sending a blank replacement.
  const existingProviders = useMemo(
    () => ({ ...orgConfigQuery.data?.providers, ...config?.providers }),
    [orgConfigQuery.data, config],
  );
  // Cache stays visible; the off-state panel shows one notice.
  const cacheOff = sectionEnforcement(configQuery, "cache") === "not_enforced";
  const TABS = providerTabsFor();
  const tabSlugShown = TABS[providerTabIndex(TABS, tabSlug)].slug;
  const tab = providerTabIndex(TABS, tabSlug);
  const rows = useMemo(
    () =>
      config || orgConfigQuery.data
        ? buildProviderRows(config, orgConfigQuery.data, currentHealth)
        : undefined,
    [config, orgConfigQuery.data, currentHealth],
  );
  // A model id two providers list: which one a plain id reaches. A provider
  // the push leaves out is not on the gateway, so it is not counted.
  const duplicateSource = useMemo(
    () =>
      (rows || []).map((row) => ({
        id: row.id,
        models: row.models,
        pushed: row.status !== "not_pushed",
      })),
    [rows],
  );
  const modelMap = config?.model_map ?? orgConfigQuery.data?.model_map;
  const loading =
    gatewayLoading || configQuery.isLoading || orgConfigQuery.isLoading;
  // Providers come from the gateway config, with the org config as the
  // fallback. While either read has failed the list is never called empty:
  // with nothing to show the page says it could not load, and a list already
  // in hand stays up under a notice that it could not be refreshed.
  const listReadFailed = configQuery.isError || orgConfigQuery.isError;
  const hasRows = Array.isArray(rows) && rows.length > 0;
  const failed = listReadFailed && !loading && !hasRows;
  const refreshFailed = listReadFailed && hasRows;
  // Saved settings never read: the rows are the gateway's own providers.
  const rowsFromGatewayOnly = orgConfigQuery.isError && !orgConfigQuery.data;
  const retryList = () => {
    if (configQuery.isError) configQuery.refetch();
    if (orgConfigQuery.isError) orgConfigQuery.refetch?.();
    if (statsFailed) healthQuery.refetch?.();
  };
  // An empty list holds the one Add provider in its tile (ProviderList), so
  // the header's primary is not drawn beside it.
  const listEmpty =
    tab === 0 && !loading && Array.isArray(rows) && rows.length === 0;

  // Routing and Cache are forms over the gateway's stored config. Until it
  // is read they show nothing to edit: a default must never pass for a
  // stored value, and an edit made early must not be wiped when the read
  // lands. A failed read says so, with Retry.
  const configForm = (form) => {
    if (config) return form;
    if (configQuery.isError) {
      const reason = readError(configQuery.error);
      return (
        <GatewayEmptyState
          icon="providers"
          title="The gateway config could not be loaded"
          description={`The gateway's config did not load${
            reason ? `: ${reason}` : ""
          }. Check that the gateway is reachable, then try again.`}
          actionLabel="Try again"
          onAction={() => configQuery.refetch()}
        />
      );
    }
    return (
      <Skeleton
        variant="rounded"
        height={320}
        data-testid="provider-config-loading"
      />
    );
  };

  const handleTabChange = useCallback(
    (_, index) => {
      const slug = TABS[index].slug;
      navigate(
        slug
          ? `${paths.dashboard.gateway.providers}/${slug}`
          : paths.dashboard.gateway.providers,
        { replace: true },
      );
    },
    [navigate, TABS],
  );

  const handleReload = () => {
    if (!canEdit || !gatewayId) return;
    // A reload the gateway did not apply is reported once, as a warning, by
    // useGatewayConfigWrite; neither toast here runs for it.
    reload.mutate(gatewayId, {
      onSuccess: () => {
        enqueueSnackbar("Configuration reloaded", { variant: "success" });
      },
      onError: () => {
        enqueueSnackbar("Failed to reload config", { variant: "error" });
      },
    });
  };

  const openAddProvider = useCallback((presetId = "openai") => {
    setQuickEditProvider(null);
    setAddPreset(presetId);
    setAddOpen(true);
  }, []);

  const handleQuickConnect = useCallback(
    (presetId) => {
      if (!canEdit) return;
      if (presetId !== "custom") {
        const existingKey = Object.keys(existingProviders || {}).find(
          (k) => k.toLowerCase() === presetId.toLowerCase(),
        );
        if (existingKey && existingProviders[existingKey]) {
          setQuickEditProvider({
            name: existingKey,
            config: existingProviders[existingKey],
          });
          setAddOpen(true);
          return;
        }
      }
      openAddProvider(presetId);
    },
    [canEdit, existingProviders, openAddProvider],
  );

  if (redirectToAccounts) {
    return <Navigate to={paths.dashboard.gateway.accounts} replace />;
  }

  return (
    <GatewayPageFrame
      adminNotice
      title="Providers"
      description={
        <>
          Manage provider API keys for AI Gateway routing, or use OAuth in{" "}
          <Link
            component={RouterLink}
            href={paths.dashboard.gateway.accounts}
            underline="hover"
            color="primary.main"
            fontWeight={600}
            data-testid="providers-to-accounts-link"
          >
            Connected Accounts (BYOS) →
          </Link>
        </>
      }
      testId="gateway-providers-page"
      actions={
        <>
          <CreditBalanceChip />
          {!listEmpty && (
            <GatewayAdminOnly allowed={canEdit}>
              <Button
                variant="contained"
                color="primary"
                startIcon={<FaIcon name="add" />}
                onClick={() => openAddProvider("openai")}
                disabled={!canEdit || loading || failed}
                data-testid="add-provider-key-btn"
              >
                Add provider key
              </Button>
            </GatewayAdminOnly>
          )}
          <Tooltip title="More actions">
            <IconButton
              aria-label="More provider actions"
              aria-haspopup="menu"
              aria-expanded={Boolean(moreAnchorEl)}
              onClick={(e) => setMoreAnchorEl(e.currentTarget)}
              data-testid="providers-more-actions-btn"
              size="small"
            >
              <Iconify icon="solar:menu-dots-bold" width={18} />
            </IconButton>
          </Tooltip>
          <Menu
            anchorEl={moreAnchorEl}
            open={Boolean(moreAnchorEl)}
            onClose={() => setMoreAnchorEl(null)}
            anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
            transformOrigin={{ vertical: "top", horizontal: "right" }}
          >
            <GatewayAdminOnly allowed={canEdit} display="block">
              <MenuItem
                component="button"
                type="button"
                onClick={() => {
                  setMoreAnchorEl(null);
                  handleReload();
                }}
                disabled={!canEdit || !gatewayId || reload.isPending}
                sx={{ width: "100%" }}
              >
                <ListItemIcon>
                  <FaIcon name="reload" />
                </ListItemIcon>
                <ListItemText>
                  {reload.isPending ? "Reloading..." : "Reload config"}
                </ListItemText>
              </MenuItem>
            </GatewayAdminOnly>
          </Menu>
        </>
      }
    >
      <Stack spacing={2}>
      {(location.state?.from === "settings" ||
        new URLSearchParams(location.search).get("from") === "settings") && (
        <Box
          data-testid="back-to-settings-breadcrumb"
          sx={{ display: "flex", alignItems: "center", gap: 1 }}
        >
          <Link
            component={RouterLink}
            href="/dashboard/settings/user-management"
            underline="hover"
            color="text.secondary"
            variant="body2"
          >
            ← Back to Settings
          </Link>
          <Typography variant="body2" color="text.disabled">
            /
          </Typography>
          <Typography variant="body2" color="text.primary">
            AI providers (BYOK)
          </Typography>
        </Box>
      )}
      <CustomTabs
        value={tab}
        onChange={handleTabChange}
        variant="scrollable"
        allowScrollButtonsMobile
        sx={{ borderBottom: 1, borderColor: "divider" }}
      >
        {TABS.map((t) => (
          <Tab
            key={t.label}
            label={t.label}
          />
        ))}
      </CustomTabs>

      {cacheOff && tabSlugShown !== "cache" && (
        <Typography typography="s2" color="text.secondary">
          {CACHE_OFF_LINE}
        </Typography>
      )}

      {/* One notice at a time: the list's Try again also rereads statistics. */}
      {tab === 0 &&
        !failed &&
        !refreshFailed &&
        (statsFailed ? (
          <Alert
            severity="warning"
            action={
              <Button
                color="inherit"
                disabled={healthQuery.isFetching}
                onClick={() => healthQuery.refetch()}
              >
                Try again
              </Button>
            }
          >
            Provider statistics could not be loaded. Health and traffic are
            unknown; saved provider settings remain available.
          </Alert>
        ) : statsPending ? (
          <Typography typography="s2" color="text.secondary" role="status">
            Loading provider statistics…
          </Typography>
        ) : null)}

      {tab === 0 && refreshFailed && (
        <Alert
          severity="warning"
          action={
            <Button color="inherit" onClick={retryList}>
              Try again
            </Button>
          }
        >
          {rowsFromGatewayOnly
            ? "Saved provider settings could not be loaded. The list shows the providers on the gateway and may leave out saved ones not yet pushed."
            : "The provider list could not be refreshed. It shows the providers from the last read and may be out of date."}
        </Alert>
      )}

      {tab === 0 &&
        (failed ? (
          <GatewayEmptyState
            icon="providers"
            title="Providers could not be loaded"
            description="The provider list did not load. Check that the gateway is reachable, then try again."
            actionLabel="Try again"
            onAction={retryList}
          />
        ) : (
          <ProviderList
            rows={rows}
            loading={loading}
            gatewayId={gatewayId}
            canWrite={canEdit}
            onAdd={() => openAddProvider("openai")}
            managedOffered={managedOffered}
            orgProviders={currentHealth?.providers}
          />
        ))}

      {tab === 0 && !failed && (
        <DuplicateModelNotice providers={duplicateSource} modelMap={modelMap} />
      )}

      {tab === 0 && !failed && (
        <ByokOverviewStrip
          rows={rows}
          existingProviders={existingProviders}
          canEdit={canEdit}
          onQuickConnect={handleQuickConnect}
        />
      )}
      {tabSlugShown === "routing" &&
        configForm(<RoutingConfigView config={config} gatewayId={gatewayId} />)}
      {tabSlugShown === "cache" &&
        configForm(<CacheStatusView config={config} gatewayId={gatewayId} />)}

      <AddProviderDialog
        open={addOpen}
        onClose={() => {
          setAddOpen(false);
          setQuickEditProvider(null);
        }}
        gatewayId={gatewayId}
        provider={quickEditProvider}
        initialPreset={addPreset}
        existingProviders={existingProviders}
        existingNames={Object.keys(existingProviders)}
      />
      </Stack>
    </GatewayPageFrame>
  );
}
