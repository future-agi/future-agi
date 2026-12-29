import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Link,
  MenuItem,
  Skeleton,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import { useNavigate } from "react-router-dom";

import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import {
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
  GatewayPageFrame,
  GatewayStatusChip,
  InfoHint,
} from "../../components/frame";
import StackedRowCards from "../../components/StackedRowCards";
import useCardLayout from "../../components/useCardLayout";
import { useGatewayContext } from "../../context/useGatewayContext";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import {
  providerReadState,
  useModelProviders,
  useModelReadScope,
} from "../hooks/useCatalogRows";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import DuplicateModelNotice from "../duplicateModels";
import ConnectedAccountModelsStrip from "./ConnectedAccountModelsStrip";
import { formatPerMillion, formatTokenCount } from "../catalog";
import { modelPath } from "../modelLinks";
import {
  extractGatewayModelPricing,
  findGatewayModel,
  orgModelPageId,
} from "../orgServed";

const CENTRED = { display: "flex", alignItems: "center" };
const DEFAULT_COL_DEF = { cellStyle: CENTRED };
const providerId = (provider) => String(provider?.id || provider?.name || "");
const providerName = (provider) =>
  provider?.display_name || provider?.name || providerId(provider);
const listOf = (value) => (Array.isArray(value) ? value : []);

const DISCOVERY_TIME_FIELDS = [
  "models_discovered_at",
  "discovered_at",
  "last_synced_at",
  "synced_at",
  "updated_at",
];

function resolveModelsDiscoveredAt(providerList, dataUpdatedAt) {
  let latestMs = 0;
  for (const item of listOf(providerList)) {
    for (const field of DISCOVERY_TIME_FIELDS) {
      const raw = item?.[field];
      if (!raw) continue;
      const parsed = Date.parse(raw);
      if (Number.isFinite(parsed) && parsed > latestMs) latestMs = parsed;
    }
  }
  if (latestMs > 0) return latestMs;
  return Number.isFinite(dataUpdatedAt) && dataUpdatedAt > 0
    ? dataUpdatedAt
    : null;
}

function formatDiscoveredTime(timestampMs) {
  if (!timestampMs) return null;
  return new Date(timestampMs).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  });
}

// A long name or id is cut to the column with an ellipsis; the full value is
// on hover (a block link, so noWrap can draw the ellipsis).
function ModelCell({ data }) {
  return (
    <Box sx={{ minWidth: 0, lineHeight: 1.4 }}>
      <Link
        component={RouterLink}
        href={modelPath(data.id)}
        state={{ gatewayModelOrigin: "your" }}
        typography="s1"
        color="inherit"
        underline="hover"
        noWrap
        title={data.name}
        sx={{ display: "block" }}
      >
        {data.name}
      </Link>
      <Typography typography="s2" color="text.secondary" title={data.id} noWrap>
        {data.id}
      </Typography>
    </Box>
  );
}
ModelCell.propTypes = { data: PropTypes.object.isRequired };

function ProviderCell({ value }) {
  return (
    <Typography typography="s1" noWrap title={value} sx={{ minWidth: 0 }}>
      {value}
    </Typography>
  );
}
ProviderCell.propTypes = { value: PropTypes.string };

const NOT_KNOWN = "Not known";
const shownPrice = (value) =>
  value == null ? NOT_KNOWN : formatPerMillion(value);

function shownPrices({ input, output }) {
  if (input == null && output == null) return NOT_KNOWN;
  return `${shownPrice(input)} / ${shownPrice(output)}`;
}

function StatusCell({ data }) {
  return (
    <Tooltip
      title={
        data.statusReason ||
        (data.pushed
          ? "The provider is configured. A successful request has not been verified."
          : "This provider has not been synced to the gateway. Open Providers to check its configuration.")
      }
    >
      <Box component="span" sx={{ display: "inline-flex" }}>
        <GatewayStatusChip
          tone={
            data.providerAccessState === "ready" && data.pushed
              ? "neutral"
              : "warning"
          }
          label={data.status}
        />
      </Box>
    </Tooltip>
  );
}
StatusCell.propTypes = { data: PropTypes.object.isRequired };

// The row itself opens the model's Overview; these jump straight to a tab.
// Each is a link (so it opens in a new tab too) drawn as an icon button.
const ROW_ACTIONS = [
  ["try", "Try it", "solar:play-linear"],
  ["api", "API", "solar:code-square-linear"],
];

function ActionCell({ data }) {
  return (
    <Box
      role="group"
      aria-label={`Open ${data.id}`}
      onKeyDown={(e) => e.stopPropagation()}
      sx={{ display: "flex", alignItems: "center", gap: 0.5 }}
    >
      {ROW_ACTIONS.map(([tab, label, icon]) => (
        <Tooltip key={tab} title={label}>
          <IconButton
            size="small"
            component={RouterLink}
            href={modelPath(data.id, tab)}
            state={{ gatewayModelOrigin: "your" }}
            aria-label={label}
            onClick={(e) => e.stopPropagation()}
            sx={{ color: "text.secondary" }}
          >
            <Iconify icon={icon} width={16} />
          </IconButton>
        </Tooltip>
      ))}
    </Box>
  );
}
ActionCell.propTypes = { data: PropTypes.object.isRequired };

function HiddenHeader({ displayName }) {
  return <Box sx={visuallyHidden}>{displayName}</Box>;
}
HiddenHeader.propTypes = { displayName: PropTypes.string };

const COLUMNS = [
  {
    field: "name",
    headerName: "Model",
    minWidth: 260,
    flex: 2,
    sort: "asc",
    cellRenderer: ModelCell,
  },
  {
    field: "providerName",
    headerName: "Provider",
    minWidth: 160,
    flex: 1,
    cellRenderer: ProviderCell,
  },
  {
    field: "status",
    headerName: "Gateway status",
    minWidth: 150,
    flex: 1,
    cellRenderer: StatusCell,
  },
  {
    field: "price",
    headerName: "Input / output per 1M",
    minWidth: 170,
    flex: 1,
    cellRenderer: ProviderCell,
  },
  {
    field: "context",
    headerName: "Context window",
    minWidth: 140,
    flex: 1,
    cellRenderer: ProviderCell,
  },
  {
    colId: "actions",
    // No visible header: the name stays for screen readers and the column
    // chooser.
    headerName: "Actions",
    headerComponent: HiddenHeader,
    suppressHeaderMenuButton: true,
    width: 96,
    minWidth: 96,
    maxWidth: 96,
    resizable: false,
    sortable: false,
    cellRenderer: ActionCell,
  },
];

// An isolated own-provider index: never reads the managed catalog or a wallet,
// and never merges metadata-free models into a priced catalog row.
export default function OrgModelsPage({ catalogOffered = false }) {
  const navigate = useNavigate();
  const { gatewayId } = useGatewayContext();
  const { canEdit } = useGatewayAdmin();
  const scope = useModelReadScope(gatewayId);
  const providers = useModelProviders(gatewayId, scope);
  const providerAccessState = providerReadState(providers);
  const [search, setSearch] = useState("");
  const [provider, setProvider] = useState("");
  const providerList = providers.data?.providers;
  const gatewayModels = providers.data?.gateway_models;
  // The org's model map: an entry decides which provider a plain id that two
  // providers list reaches.
  const gatewayConfig = useGatewayConfig(gatewayId);

  const options = useMemo(
    () =>
      listOf(providerList)
        .filter((item) => providerId(item))
        .map((item) => ({ id: providerId(item), name: providerName(item) }))
        .sort((a, b) => a.name.localeCompare(b.name)),
    [providerList],
  );
  const rows = useMemo(
    () =>
      listOf(providerList).flatMap((item) => {
        const id = providerId(item);
        return [...new Set(listOf(item?.models))].flatMap((model) => {
          // Use the same qualified route contract as provider drawers and detail.
          // Check only this provider: another provider's matching model is not its route.
          const pageId = orgModelPageId([item], id, model);
          if (!pageId) return [];
          const facts = extractGatewayModelPricing(
            findGatewayModel(gatewayModels, pageId, [item]),
          );
          return [
            {
              id: pageId,
              name: model,
              providerId: id,
              providerName: providerName(item),
              pushed: item.pushed !== false,
              providerAccessState,
              status:
                providerAccessState !== "ready"
                  ? "Access not verified"
                  : item.pushed === false
                    ? "Not ready"
                    : "Configured",
              statusReason:
                providerAccessState !== "ready"
                  ? "The provider read failed. These are previously loaded routes, not verified current access."
                  : item.pushed === false
                    ? String(item.status_reason || "")
                    : "",
              price: shownPrices(facts),
              context: facts.context
                ? `${formatTokenCount(facts.context)} tokens`
                : NOT_KNOWN,
            },
          ];
        });
      }),
    [providerList, gatewayModels, providerAccessState],
  );
  const visible = useMemo(() => {
    const words = search.trim().toLowerCase().split(/\s+/).filter(Boolean);
    return rows.filter((row) => {
      const text = `${row.id} ${row.providerName}`.toLowerCase();
      return (
        (!provider || row.providerId === provider) &&
        words.every((word) => text.includes(word))
      );
    });
  }, [rows, search, provider]);
  const clearFilters = () => {
    setSearch("");
    setProvider("");
  };
  const stacked = useCardLayout();
  const failed = providerAccessState === "error";
  const loading = !gatewayId || providerAccessState === "pending";
  const discoveredAt = useMemo(
    () =>
      providerAccessState === "ready"
        ? resolveModelsDiscoveredAt(providerList, providers.dataUpdatedAt)
        : null,
    [providerAccessState, providerList, providers.dataUpdatedAt],
  );
  const discoveredLabel = formatDiscoveredTime(discoveredAt);

  let body;
  if (failed && !providers.data) {
    body = (
      <GatewayEmptyState
        icon="providers"
        title="Could not load your models"
        description="The provider list could not be read. Try again to see your configured models."
        actionLabel="Try again"
        actionDisabled={providers.isFetching}
        onAction={() => providers.refetch()}
      />
    );
  } else if (loading) {
    body = (
      <Box role="status" aria-label="Loading your models" aria-live="polite">
        <Skeleton variant="rounded" height={32} sx={{ mb: 1 }} />
        {Array.from({ length: 6 }, (_, i) => (
          <Skeleton
            key={i}
            variant="rectangular"
            height={36}
            sx={{ mb: 0.5 }}
          />
        ))}
      </Box>
    );
  } else if (!rows.length && !failed) {
    body = (
      <GatewayEmptyState
        icon="providers"
        title="No models configured"
        description={
          canEdit
            ? "Add a provider or configure models for an existing provider on the Providers page."
            : "Ask an Owner or Admin to add a provider or configure its models on the Providers page. You can view the current providers there."
        }
        actionLabel={canEdit ? "Add provider" : "View providers"}
        onAction={() => navigate(paths.dashboard.gateway.providers)}
      />
    );
  } else {
    body = (
      <>
        <GatewayFilterBar
          search={search}
          onSearchChange={setSearch}
          searchPlaceholder="Search your models"
          actions={
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                flexWrap: "wrap",
                gap: 1.5,
              }}
            >
              <Typography
                typography="s2"
                color="text.secondary"
                aria-live="polite"
              >
                {visible.length === rows.length
                  ? `${rows.length} configured ${rows.length === 1 ? "model" : "models"}`
                  : `${visible.length} of ${rows.length} configured ${rows.length === 1 ? "model" : "models"}`}
              </Typography>
              {discoveredLabel && (
                <Typography
                  typography="s2"
                  color="text.secondary"
                  data-testid="org-models-last-discovered"
                >
                  Last discovered: {discoveredLabel}
                </Typography>
              )}
              <Button
                size="small"
                variant="outlined"
                disabled={providers.isFetching}
                onClick={() => providers.refetch()}
              >
                Refresh
              </Button>
            </Box>
          }
        >
          <TextField
            select
            size="small"
            label="Provider"
            value={provider}
            onChange={(event) => setProvider(event.target.value)}
            SelectProps={{ displayEmpty: true }}
            InputLabelProps={{ shrink: true }}
            sx={{
              minWidth: 200,
              maxWidth: "100%",
              flex: { xs: "1 1 100%", sm: "0 1 240px" },
            }}
          >
            <MenuItem value="">All providers</MenuItem>
            {options.map((option) => (
              <MenuItem key={option.id} value={option.id}>
                {option.name}
              </MenuItem>
            ))}
          </TextField>
        </GatewayFilterBar>
        {stacked && visible.length > 0 ? (
          <StackedRowCards
            aria-label="Your models"
            rows={visible}
            getId={(row) => row.id}
            onOpen={(row) => {
              const path = modelPath(row.id);
              if (path)
                navigate(path, { state: { gatewayModelOrigin: "your" } });
            }}
            renderTitle={(row) => row.name}
            renderMeta={(row) => [
              row.providerName,
              <ActionCell key="open" data={row} />,
            ]}
            renderStatus={(row) => <StatusCell data={row} />}
          />
        ) : (
          <GatewayGrid
            rowData={visible}
            columnDefs={COLUMNS}
            defaultColDef={DEFAULT_COL_DEF}
            stateKey="gateway-org-models-v1"
            getRowId={(params) => params.data.id}
            rowHeight={60}
            onRowClicked={(event) => {
              if (event?.event?.target?.closest?.("a")) return;
              const path = modelPath(event?.data?.id);
              if (path)
                navigate(path, { state: { gatewayModelOrigin: "your" } });
            }}
            rowStyle={{ cursor: "pointer" }}
            emptyState={{
              variant: "no-results",
              title:
                failed && !rows.length
                  ? "No saved models to show"
                  : "No models match",
              description:
                failed && !rows.length
                  ? "Try the provider read again to check your current models."
                  : "This search covers configured provider models only. Try another search, or set up a provider to add more models.",
              actionLabel: search || provider ? "Clear filters" : undefined,
              onAction: clearFilters,
            }}
          />
        )}
        {!failed &&
          rows.length > 0 &&
          visible.length === 0 &&
          (search || provider) && (
            <Box
              data-testid="org-models-no-match-guidance"
              sx={{
                p: 1.5,
                borderRadius: 1,
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.paper",
                display: "flex",
                flexWrap: "wrap",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 1.5,
              }}
            >
              <Typography typography="s2" color="text.secondary">
                {search.trim()
                  ? `"${search.trim()}" is not configured on your connected providers.`
                  : "No configured models match the selected provider."}
              </Typography>
              <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1 }}>
                <Button
                  size="small"
                  variant="outlined"
                  component={RouterLink}
                  href={paths.dashboard.gateway.providers}
                >
                  {canEdit ? "Set up a provider" : "View providers"}
                </Button>
                {catalogOffered && (
                  <Button
                    size="small"
                    variant="outlined"
                    component={RouterLink}
                    href={paths.dashboard.gateway.models}
                  >
                    Browse provider catalog
                  </Button>
                )}
              </Box>
            </Box>
          )}
        <Typography typography="s2" color="text.secondary" component="p">
          Prices and context windows come from the gateway&apos;s model list. This
          list doesn&apos;t report the model type.
          <InfoHint
            label="About this list"
            title="Configured does not verify that a request will succeed. Not ready means the provider has not been synced to the gateway."
          />
        </Typography>
      </>
    );
  }

  return (
    <GatewayPageFrame
      title="Your models"
      description="Models configured through your own providers. Open a model to inspect its route, try a request or get API code."
      actions={
        <>
          {catalogOffered && (
            <Button
              component={RouterLink}
              href={paths.dashboard.gateway.models}
              variant="outlined"
            >
              Catalog
            </Button>
          )}
          <Button
            component={RouterLink}
            href={paths.dashboard.gateway.providers}
            variant="outlined"
          >
            Providers
          </Button>
          <Button
            component={RouterLink}
            href={`${paths.dashboard.gateway.models}/auto`}
            variant="outlined"
          >
            Auto routing
          </Button>
        </>
      }
    >
      {failed && providers.data && (
        <Alert
          severity="warning"
          action={
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              disabled={providers.isFetching}
              onClick={() => providers.refetch()}
            >
              Try again
            </Button>
          }
        >
          Provider access may be stale. Showing previously loaded routes; access
          is not verified.
        </Alert>
      )}
      {!loading && (
        <DuplicateModelNotice
          providers={providerList}
          modelMap={gatewayConfig.data?.model_map}
        />
      )}
      <ConnectedAccountModelsStrip />
      {body}
    </GatewayPageFrame>
  );
}

OrgModelsPage.propTypes = { catalogOffered: PropTypes.bool };
