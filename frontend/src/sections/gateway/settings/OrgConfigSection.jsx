import { getGatewayAuthenticationErrorMessage } from "src/utils/errorUtils";
import React, { useEffect, useMemo, useRef, useState } from "react";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import { useOrganization } from "src/contexts/OrganizationContext";
import PropTypes from "prop-types";
import { useNavigate, useSearchParams } from "react-router-dom";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Skeleton from "@mui/material/Skeleton";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import { getErrorMessage } from "../../settings/integrations/utils";

import {
  GatewayEmptyState,
  GatewayGrid,
  GatewayStatusChip,
} from "../components/frame";
import { useGatewayContext } from "../context/useGatewayContext";
import EventTime from "../components/EventTime";
import StackedRowCards from "../components/StackedRowCards";
import useCardLayout from "../components/useCardLayout";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import {
  useGatewayConfig,
  useProviderHealth,
} from "../providers/hooks/useGatewayConfig";
import {
  useCreateOrgConfig,
  useOrgConfig,
} from "../providers/hooks/useOrgConfig";
import ConfigHistoryDrawer from "./ConfigHistoryDrawer";
import OrgConfigEditor from "./OrgConfigEditor";
import { orgConfigSections } from "./orgConfigSections";
import MetricStrip from "src/components/metric-strip";
import { SettingsPanel } from "./ui";
import { EMPTY } from "../utils/formatters";
import { guardrailsAreOff } from "../utils/guardrailPipeline";
import {
  enforcementUnknownCause,
  sectionEnforcement,
} from "./sectionEnforcement";

const LINKED_TABS = ["budgets", "security"];

// An org cache TTL as the gateway reads it: seconds (Django stores 300 for
// "5m") or the duration text an older save kept; 300 s when none is set.
function formatCacheTtl(value) {
  if (value === undefined || value === null || value === "") return "5m";
  if (typeof value === "string" && !/^\d+$/.test(value.trim())) return value;
  const seconds = Number(value);
  if (!Number.isFinite(seconds)) return String(value);
  if (seconds > 0 && seconds % 3600 === 0) return `${seconds / 3600}h`;
  if (seconds > 0 && seconds % 60 === 0) return `${seconds / 60}m`;
  return `${seconds}s`;
}

// The Cache figure shows only what the gateway applies for an org: on or off
// and the TTL. Whether this gateway runs response caching at all comes from
// its own org_sections_enforced, never from anything else.
function cacheSummary(cacheConfig, gatewayConfigQuery) {
  const state = sectionEnforcement(gatewayConfigQuery, "cache");
  if (state === "not_enforced") {
    return {
      value: "Off on this gateway",
      caption: cacheConfig.enabled
        ? "Saved, not applied: response caching is off on this gateway"
        : "Response caching is off on this gateway.",
    };
  }
  if (!cacheConfig.enabled) {
    return { value: "Disabled", caption: "Not configured" };
  }
  const ttl = `TTL ${formatCacheTtl(cacheConfig.default_ttl ?? cacheConfig.defaultTtl)}`;
  const unknown = state === "unknown";
  return {
    value: "Enabled",
    caption: unknown ? `${ttl} · enforcement unknown` : ttl,
  };
}

// Centred in the 40 px row, the dash as well as the chips.
function GapCell({ value }) {
  return (
    <Box sx={{ display: "flex", alignItems: "center", height: 1 }}>
      {value ? (
        <GatewayStatusChip tone={value.tone} label={value.label} />
      ) : (
        <Typography typography="s2" color="text.disabled">
          —
        </Typography>
      )}
    </Box>
  );
}

GapCell.propTypes = { value: PropTypes.object };

// The reasons in full, wrapped (the row grows to fit; the tooltip keeps
// the full text too). A two-line clamp cut a reason at 1024.
function WhyCell({ value }) {
  const text = (value || []).join(" ");
  return (
    <Box sx={{ display: "flex", alignItems: "center", minHeight: 40, py: 1 }}>
      <Typography
        typography="s1"
        color={text ? "text.primary" : "text.disabled"}
        sx={{ whiteSpace: "normal", lineHeight: 1.5 }}
      >
        {text || EMPTY}
      </Typography>
    </Box>
  );
}

WhyCell.propTypes = { value: PropTypes.arrayOf(PropTypes.string) };

// The minimums add up to 730 px, inside the 742 px the card leaves the grid
// at 1024. Each holds its header, "Routing and fallbacks", "12 fallback
// chains" and the widest chip whole; Why, whose rows grow to fit its wrapped
// reason, gives up the most. From 1280 up the columns flex past them, as
// before.
const COLUMNS = [
  { field: "section", headerName: "Section", minWidth: 160, flex: 1 },
  { field: "saved", headerName: "Saved", minWidth: 160, flex: 1 },
  {
    field: "gap",
    headerName: "On this gateway",
    minWidth: 230,
    flex: 1.2,
    cellRenderer: GapCell,
    comparator: (a, b) => (a?.label || "").localeCompare(b?.label || ""),
  },
  {
    field: "reasons",
    headerName: "Why",
    minWidth: 180,
    flex: 2.5,
    wrapText: true,
    autoHeight: true,
    cellRenderer: WhyCell,
    valueFormatter: ({ value }) => (value || []).join(" "),
    tooltipValueGetter: ({ value }) => (value || []).join("\n\n") || null,
  },
];

// Gateway settings > Org config: the organization's active gateway config,
// a few headline figures, and one row per section with what it holds and
// where this gateway does not apply it. A row opens the editor at its tab.
// Anyone may open the editor and the version history to read them; saving a
// config and activating a version are Owner or Admin only (the editor and the
// history drawer gate their own write controls).
export default function OrgConfigSection() {
  const { canEdit } = useGatewayAdmin();
  const {
    data: loadedConfig,
    dataUpdatedAt,
    isLoading,
    error,
    refetch,
  } = useOrgConfig();
  const { gatewayId } = useGatewayContext();
  const { currentOrganizationId } = useOrganization();
  const [lastSave, setLastSave] = useState(null);
  const [activation, setActivation] = useState(null);
  const readyScope = useRef(null);
  const scope = JSON.stringify([currentOrganizationId, gatewayId]);
  const latestRead = useRef(null);
  latestRead.current = { scope, dataUpdatedAt };
  // Activation returns the selected config even if its follow-up read fails
  // or still has the pre-save cache. Use that confirmed result until the next
  // successful read, so reopening cannot resurrect a superseded local save.
  const activeConfig =
    activation?.scope === scope && activation.readAt === dataUpdatedAt
      ? activation.config
      : loadedConfig;
  const onActivated = (config) => {
    if (latestRead.current.scope !== scope) return;
    setActivation({
      scope,
      config,
      readAt: latestRead.current.dataUpdatedAt,
    });
  };
  // After the first successful read, background failures must not unmount an
  // editor with a draft or a pending save (and lose its eventual receipt).
  if (!isLoading && !error) readyScope.current = scope;
  const hasLoaded = readyScope.current === scope;
  // Receipts contain only scope, version and apply evidence, never config or
  // credentials. They live for this settings visit, not in browser storage.
  useEffect(() => {
    setLastSave(null);
    setActivation(null);
  }, [currentOrganizationId, gatewayId]);
  const receipt =
    lastSave?.organizationId === currentOrganizationId &&
    lastSave?.gatewayId === gatewayId
      ? lastSave
      : null;
  const { data: providerHealth } = useProviderHealth(gatewayId);
  const gatewayConfigQuery = useGatewayConfig(gatewayId);
  const createMutation = useCreateOrgConfig();
  const [editorTab, setEditorTab] = useState(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  // Below 640 px the Sections list is stacked cards (shell contract 5).
  const stacked = useCardLayout();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  // A bounded deep link into the existing editor, not a second budget form.
  // Loading/errors below still gate opening; the editor owns write access.
  const section = searchParams.get("section");
  const linkedTab =
    searchParams.get("tab") === "org-config" && LINKED_TABS.includes(section)
      ? section
      : null;
  const focus = searchParams.get("focus");
  const focusAdmission = linkedTab === "budgets" && focus === "admission";
  const focusLogStorage = linkedTab === "security" && focus === "log-storage";
  const openedTab = linkedTab ?? editorTab;
  const closeEditor = () => {
    setEditorTab(null);
    if (linkedTab) {
      const next = new URLSearchParams(searchParams);
      next.delete("section");
      if (focusAdmission || focusLogStorage) next.delete("focus");
      setSearchParams(next, { replace: true });
    }
  };

  const hasConfig = Boolean(activeConfig);
  const rows = useMemo(
    () =>
      orgConfigSections(hasConfig ? activeConfig : null, gatewayConfigQuery),
    [activeConfig, hasConfig, gatewayConfigQuery],
  );

  if (isLoading && !hasLoaded) {
    return (
      <Stack spacing={2} data-testid="org-config-loading">
        <Skeleton variant="rounded" height={140} />
        <Skeleton variant="rounded" height={320} />
      </Stack>
    );
  }

  if (error && !hasLoaded) {
    return (
      <Alert
        severity="error"
        action={
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            onClick={() => refetch()}
          >
            Try again
          </Button>
        }
      >
        <AlertTitle>Organization config could not be loaded</AlertTitle>
        {getGatewayAuthenticationErrorMessage(error) ||
          getErrorMessage(
            error,
            "Try again to check which configuration is active.",
          )}
      </Alert>
    );
  }

  const guardrails = activeConfig?.guardrails || {};
  const routing = activeConfig?.routing || {};
  const cacheConfig = activeConfig?.cache || {};
  const providerCount = providerHealth?.providers?.length ?? 0;
  const checkCount =
    Object.keys(guardrails?.checks || {}).length ||
    guardrails?.rules?.length ||
    0;
  const cache = cacheSummary(cacheConfig, gatewayConfigQuery);

  // The gateway's settings report could not be read: every reported
  // section's enforcement reads unknown. Said once, here, as well as per row.
  const reportUnreadable =
    !gatewayConfigQuery?.isLoading &&
    enforcementUnknownCause(gatewayConfigQuery) === "read_failed";

  return (
    <Stack spacing={2}>
      {reportUnreadable && (
        <Alert severity="info">
          The gateway&apos;s settings report couldn&apos;t be read, so
          enforcement is shown as unknown.
        </Alert>
      )}
      {error && (
        <Alert
          severity="warning"
          action={
            <Button variant="outlined" size="small" onClick={() => refetch()}>
              Try again
            </Button>
          }
        >
          Could not refresh organization config. Last loaded settings may be
          stale; your editor draft is unchanged.
        </Alert>
      )}
      {/* The open editor shows the same receipt; say it in one place. */}
      {receipt && openedTab === null && (
        <Alert
          severity={receipt.applyState === "applied" ? "success" : "warning"}
        >
          <AlertTitle>
            {receipt.applyState === "applied"
              ? "Saved and applied to the gateway"
              : receipt.applyState === "not_applied"
                ? "Saved, not applied"
                : "Saved, application not confirmed"}
          </AlertTitle>
          <Typography variant="body2">
            {receipt.version == null
              ? "Last save: version not reported."
              : `Last save: version ${receipt.version}.`}
          </Typography>
          {receipt.applyState !== "applied" && (
            <Typography variant="body2">
              Open Edit config to review the stored version and apply it again.
            </Typography>
          )}
        </Alert>
      )}
      <SettingsPanel
        title="Organization config"
        description={
          canEdit
            ? "Your organization's gateway settings. Every save stores a new version and attempts to apply it to the gateway."
            : "Your organization's gateway settings. Only an organization Owner or Admin can change it."
        }
        actions={
          <>
            {hasConfig && (
              <Button variant="outlined" onClick={() => setHistoryOpen(true)}>
                View history
              </Button>
            )}
            {/* A member or viewer opens the config to read it (View Config);
                creating one is a write, Owner or Admin only. */}
            <GatewayAdminOnly allowed={canEdit || hasConfig}>
              <Button
                variant="contained"
                color="primary"
                onClick={() => setEditorTab("providers")}
                disabled={!canEdit && !hasConfig}
              >
                {!hasConfig
                  ? "Create custom config"
                  : canEdit
                    ? "Edit config"
                    : "View config"}
              </Button>
            </GatewayAdminOnly>
          </>
        }
      >
        {hasConfig ? (
          <Stack spacing={0.75}>
            <Stack direction="row" gap={1} alignItems="center" flexWrap="wrap">
              <GatewayStatusChip tone="healthy" label="Custom config active" />
              <Typography typography="s2" color="text.secondary">
                {`Version ${activeConfig.version || 1}`}
              </Typography>
            </Stack>
            {/* updated_at also moves when an older version is put back into
                use, which saves no new version. */}
            {(activeConfig.updated_at || activeConfig.created_at) && (
              <Typography typography="s2" color="text.secondary">
                Last updated:{" "}
                <EventTime
                  value={activeConfig.updated_at || activeConfig.created_at}
                  fallback="No update time recorded"
                />
              </Typography>
            )}
            {activeConfig.change_description && (
              <Typography typography="s2" color="text.secondary">
                Change: &ldquo;{activeConfig.change_description}&rdquo;
              </Typography>
            )}
          </Stack>
        ) : (
          <Stack spacing={0.75}>
            <Box>
              <GatewayStatusChip
                tone="neutral"
                label="Using the default config"
              />
            </Box>
            <Typography typography="s2" color="text.secondary">
              {canEdit
                ? "Your organization uses the gateway's defaults. Create a config to set your own guardrails, routing, cache and limits."
                : "Your organization uses the gateway's defaults."}
            </Typography>
          </Stack>
        )}

        {hasConfig && (
          <MetricStrip
            wrap
            items={[
              {
                key: "providers",
                label: "Providers",
                value: String(providerCount),
                hint: providerCount === 0 ? "None configured" : undefined,
              },
              {
                key: "checks",
                label: "Guardrail checks",
                value: String(checkCount),
                hint: guardrailsAreOff(gatewayConfigQuery)
                  ? "Not enforced: guardrails are off on this gateway"
                  : checkCount === 0
                    ? "Using defaults"
                    : undefined,
                testId: "org-config-checks",
              },
              {
                key: "routing",
                label: "Routing strategy",
                value: (routing.strategy || "default").replace(/[_-]/g, " "),
                hint: routing.strategy ? "Custom" : "System default",
              },
              {
                key: "cache",
                label: "Cache",
                value: cache.value,
                hint: cache.caption,
                testId: "org-config-cache",
              },
            ]}
          />
        )}
      </SettingsPanel>

      <SettingsPanel
        flat
        title="Sections"
        description="What each section holds and where this gateway doesn't apply it; MCP opens its own page."
      >
        {rows.length && stacked ? (
          <StackedRowCards
            aria-label="Sections"
            rows={rows}
            getId={(row) => row.id}
            onOpen={(row) =>
              row.opens ? navigate(row.opens) : setEditorTab(row.tab)
            }
            renderTitle={(row) => row.section}
            renderMeta={(row) => [row.saved, (row.reasons || []).join(" ")]}
            renderStatus={(row) =>
              row.gap ? (
                <GatewayStatusChip tone={row.gap.tone} label={row.gap.label} />
              ) : null
            }
          />
        ) : rows.length ? (
          <GatewayGrid
            rowData={rows}
            columnDefs={COLUMNS}
            stateKey="gateway-org-config-sections"
            getRowId={(params) => params.data.id}
            // Rows grow with their Why text, so the grid sizes to its rows.
            height="auto"
            domLayout="autoHeight"
            tooltipShowDelay={300}
            onRowClicked={(event) =>
              event.data.opens
                ? navigate(event.data.opens)
                : setEditorTab(event.data.tab)
            }
            rowStyle={{ cursor: "pointer" }}
          />
        ) : (
          <GatewayEmptyState title="No sections" />
        )}
      </SettingsPanel>

      <OrgConfigEditor
        open={openedTab !== null}
        onClose={closeEditor}
        onSaved={setLastSave}
        savedReceipt={receipt}
        onSave={(configData) => {
          if (!canEdit) return;
          createMutation.mutate(configData, { onSuccess: closeEditor });
        }}
        initialConfig={hasConfig ? activeConfig : null}
        initialConfigUpdatedAt={dataUpdatedAt}
        isSaving={createMutation.isPending}
        defaultTab={openedTab ?? "providers"}
        focusAdmission={focusAdmission}
        focusLogStorage={focusLogStorage}
      />

      <ConfigHistoryDrawer
        open={historyOpen}
        onClose={() => setHistoryOpen(false)}
        onActivated={onActivated}
        activeConfig={activeConfig}
      />
    </Stack>
  );
}
