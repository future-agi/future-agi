import React, { useCallback, useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import CircularProgress from "@mui/material/CircularProgress";
import Divider from "@mui/material/Divider";
import IconButton from "@mui/material/IconButton";
import ListItemIcon from "@mui/material/ListItemIcon";
import ListItemText from "@mui/material/ListItemText";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";

import axios, { endpoints } from "src/utils/axios";
import { useResponsive } from "src/hooks/use-responsive";
import { typography } from "src/theme/typography";
import {
  ROW_HEIGHT as ROW_HEIGHTS,
  TABLE_HEADER_HEIGHT,
} from "src/theme/sizes";
import { DIRECT_PROVIDER_CALL_NOTICE } from "src/components/custom-model-dropdown/KeysHelper";

import {
  GatewayEmptyState,
  GatewayFilterBar,
  GatewayGrid,
  GatewayStatusChip,
  LogoMark,
} from "../components/frame";
import useCardLayout from "../components/useCardLayout";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";
import ConfirmDialog from "../components/ConfirmDialog";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { GatewayIcon } from "../shell/gateway-icons";
import AddProviderDialog from "./AddProviderDialog";
import ProviderCards from "./ProviderCards";
import ProviderDetailDrawer from "./ProviderDetailDrawer";
import {
  isSavedButNotApplied,
  useRemoveProvider,
} from "./hooks/useGatewayConfig";
import { fromControl } from "./grid-events";
import FaIcon from "./ui/FaIcon";
import { maskedKey } from "./maskedKey";
import {
  SHARED_BYOK_SURFACES,
  providerBrandFor,
  providerBrandSrc,
} from "./providerBrands";
import {
  endpointLabel,
  formatCount,
  formatErrorRate,
  formatLatency,
  formatRecentFailures,
  isQuietValue,
  matchesProviderSearch,
  PROVIDER_STATUS,
  PROVIDER_STATUS_RULE_SHORT,
  providerStatusRule,
} from "./provider-rows";
import { GATEWAY_MONO } from "../utils/fonts";
import { apiFormatLabel } from "./utils";

// A grid cell's monospace text at the FA s2 token (cellStyle is plain CSS).
const MONO_CELL = {
  fontFamily: GATEWAY_MONO,
  fontSize: typography.s2.fontSize,
};

function keyPreviewFor(row) {
  const hint = maskedKey(row?.config?.key_hint);
  if (hint) return hint;
  if (row?.apiFormat === "bedrock" || row?.name === "bedrock") return "AWS IAM";
  if (row?.name === "vertex") return "Service account";
  if (row?.config?.api_key || row?.config?.has_api_key) return "••••saved";
  return "Encrypted key";
}

// Provider brand logo, name, and one meta line: the masked key preview and the
// surfaces that share the key, as plain text joined with " · " (the design
// system's table: no boxes in cells, the status badge is the only filled
// element).
function ProviderCell({ data }) {
  const theme = useTheme();
  const brand = providerBrandFor(data.name, data.apiFormat);
  const src = providerBrandSrc(brand, theme.palette.mode);
  const preview = keyPreviewFor(data);

  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 1,
        minWidth: 0,
        height: "100%",
      }}
    >
      {src ? (
        <LogoMark
          name={data.displayName}
          src={src}
          size={28}
          framed
          surface={!brand?.darkSrc ? theme.palette.common.white : undefined}
          initials={brand?.initials}
        />
      ) : (
        <LogoMark name={data.displayName} size={28} framed />
      )}
      <Box
        sx={{
          minWidth: 0,
          flex: 1,
          display: "flex",
          flexDirection: "column",
          lineHeight: 1.3,
        }}
      >
        <Typography
          typography="s1"
          fontWeight="fontWeightMedium"
          color="text.primary"
          noWrap
          title={data.displayName}
        >
          {data.displayName}
        </Typography>
        <Typography
          typography="s3"
          color="text.tertiary"
          noWrap
          data-testid={`provider-meta-${data.name}`}
        >
          <Box
            component="span"
            data-testid={`provider-key-${data.name}`}
            sx={{ fontFamily: GATEWAY_MONO }}
          >
            {preview}
          </Box>
          {" · "}
          {SHARED_BYOK_SURFACES.join(" · ")}
        </Typography>
      </Box>
    </Box>
  );
}

ProviderCell.propTypes = { data: PropTypes.object.isRequired };

// The status the providers read derives from the org's own requests, plus any
// live connectivity probe result (200 OK · XXms).
function StatusCell({ data, context }) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const status = PROVIDER_STATUS[data.status] || PROVIDER_STATUS.unknown;
  const testResult = context?.testResults?.[data.name];

  return (
    <Box
      sx={{
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        alignItems: "flex-start",
        justifyContent: "center",
        height: "100%",
        gap: 0.35,
      }}
    >
      {testResult ? (
        <Box
          component="span"
          data-testid={`test-result-${data.name}`}
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            px: 0.85,
            py: 0.2,
            borderRadius: 99,
            fontSize: 11,
            fontWeight: 600,
            fontFamily: GATEWAY_MONO,
            color: testResult.ok ? "success.main" : "error.main",
            bgcolor: alpha(
              testResult.ok
                ? theme.palette.success.main
                : theme.palette.error.main,
              isDark ? 0.18 : 0.1,
            ),
          }}
          title={testResult.detail}
        >
          {testResult.ok ? `200 OK · ${testResult.ms}ms` : testResult.label}
        </Box>
      ) : (
        <GatewayStatusChip tone={status.tone} label={status.label} />
      )}
      {data.statusReason && !testResult && (
        <Typography
          typography="s3"
          color="text.secondary"
          noWrap
          title={data.statusReason}
          sx={{ maxWidth: "100%" }}
        >
          {data.statusReason}
        </Typography>
      )}
    </Box>
  );
}

StatusCell.propTypes = {
  data: PropTypes.object.isRequired,
  context: PropTypes.object,
};

// Every row action in the row's "⋯" menu (the design system's table): Test
// connection, View details, Edit and Remove, Remove last after a divider.
// The row click opens details too.
function ActionsCell({ data, context }) {
  const [anchorEl, setAnchorEl] = useState(null);
  const { canWrite, testingId, onTest, onOpen, onEdit, onRemove } = context;
  const testing = testingId === data.name;

  const pick = (fn) => (event) => {
    event.stopPropagation();
    setAnchorEl(null);
    fn(data);
  };

  // MUI's MenuList clones its direct child for focus, so an item is the
  // menu's own child whenever it can be used (as Reload config is).
  const adminItem = (label, icon, onClick, danger = false) => {
    const item = (
      <MenuItem
        component="button"
        type="button"
        aria-label={`${label} provider ${data.name}`}
        onClick={pick(onClick)}
        disabled={!canWrite}
        sx={{ width: "100%", ...(danger && { color: "error.main" }) }}
      >
        <ListItemIcon sx={danger ? { color: "error.main" } : undefined}>
          <FaIcon name={icon} />
        </ListItemIcon>
        <ListItemText>{label}</ListItemText>
      </MenuItem>
    );
    return canWrite ? (
      item
    ) : (
      <GatewayAdminOnly allowed={false} display="block">
        {item}
      </GatewayAdminOnly>
    );
  };

  return (
    <Box sx={{ display: "flex", alignItems: "center", height: "100%" }}>
      <Tooltip title={testing ? "Testing connection…" : "More actions"}>
        <IconButton
          size="small"
          aria-label={`More actions for provider ${data.name}`}
          aria-haspopup="menu"
          aria-expanded={Boolean(anchorEl)}
          aria-busy={testing || undefined}
          onClick={(event) => {
            event.stopPropagation();
            setAnchorEl(event.currentTarget);
          }}
        >
          {testing ? <CircularProgress size={14} /> : <FaIcon name="more" />}
        </IconButton>
      </Tooltip>
      <Menu
        anchorEl={anchorEl}
        open={Boolean(anchorEl)}
        onClose={(event) => {
          event?.stopPropagation?.();
          setAnchorEl(null);
        }}
        onClick={(event) => event.stopPropagation()}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <MenuItem
          component="button"
          type="button"
          aria-label={`Test provider ${data.name}`}
          data-testid={`test-provider-${data.name}`}
          disabled={testing}
          onClick={pick(onTest)}
          sx={{ width: "100%" }}
        >
          <ListItemIcon>
            <FaIcon name="check" />
          </ListItemIcon>
          <ListItemText>Test connection</ListItemText>
        </MenuItem>
        <MenuItem
          component="button"
          type="button"
          aria-label={`Details for provider ${data.name}`}
          onClick={pick(onOpen)}
          sx={{ width: "100%" }}
        >
          <ListItemIcon>
            <GatewayIcon name="external" size={14} />
          </ListItemIcon>
          <ListItemText>View details</ListItemText>
        </MenuItem>
        {adminItem("Edit", "edit", onEdit)}
        <Divider />
        {adminItem("Remove", "delete", onRemove, true)}
      </Menu>
    </Box>
  );
}

ActionsCell.propTypes = {
  data: PropTypes.object.isRequired,
  context: PropTypes.shape({
    canWrite: PropTypes.bool,
    testingId: PropTypes.string,
    onTest: PropTypes.func.isRequired,
    onOpen: PropTypes.func.isRequired,
    onEdit: PropTypes.func.isRequired,
    onRemove: PropTypes.func.isRequired,
  }).isRequired,
};

// The design system's two-line row (src/theme/sizes.js), and plain-text
// cells line-height'd to it so their text sits on the same centre line as
// the rendered cells (logo, status, actions).
const ROW_HEIGHT = ROW_HEIGHTS.twoLine;
const TEXT_CELL = { lineHeight: `${ROW_HEIGHT - 2}px` };
const NUMERIC = { type: "rightAligned", maxWidth: 124, minWidth: 86 };

export default function ProviderList({
  rows,
  loading,
  gatewayId,
  canWrite,
  onAdd,
  managedOffered = true,
  orgProviders,
}) {
  const [search, setSearch] = useState("");
  const [openId, setOpenId] = useState(null);
  const [editTarget, setEditTarget] = useState(null);
  const [removeTarget, setRemoveTarget] = useState(null);
  const [removeOpen, setRemoveOpen] = useState(false);
  const [testingId, setTestingId] = useState(null);
  const [testResults, setTestResults] = useState({});
  const removeProvider = useRemoveProvider();
  const isPhone = useResponsive("down", "sm");
  const stacked = useCardLayout();

  const shown = useMemo(
    () =>
      rows ? rows.filter((row) => matchesProviderSearch(row, search)) : rows,
    [rows, search],
  );
  const openRow = useMemo(
    () => (rows || []).find((row) => row.id === openId) || null,
    [rows, openId],
  );

  const handleOpen = useCallback((row) => setOpenId(row.id), []);
  const handleEdit = useCallback((row) => {
    setEditTarget({ name: row.name, config: row.config });
  }, []);
  const handleRemove = useCallback((row) => {
    setRemoveTarget(row);
    setRemoveOpen(true);
  }, []);

  const handleTest = useCallback(
    async (row) => {
      if (testingId) return;
      setTestingId(row.name);
      const started = performance.now();
      try {
        const { data } = await axios.post(
          endpoints.gateway.providerCredentials.fetchModels,
          {
            provider_name: row.name,
            ...(row.baseUrl ? { base_url: row.baseUrl } : {}),
            ...(row.apiFormat ? { api_format: row.apiFormat } : {}),
          },
          { timeout: 30000 },
        );
        const res = data?.result;
        const ms = Math.max(1, Math.round(performance.now() - started));
        const count = Array.isArray(res?.models)
          ? res.models.length
          : row.models?.length ?? 0;
        setTestResults((prev) => ({
          ...prev,
          [row.name]: {
            ok: true,
            ms,
            label: `200 OK · ${ms}ms`,
            detail: `Connected (${count} models reachable)`,
          },
        }));
        enqueueSnackbar(
          `${row.displayName}: 200 OK (${ms}ms · ${count} models)`,
          { variant: "success" },
        );
      } catch (err) {
        const ms = Math.max(1, Math.round(performance.now() - started));
        const detail = err?.message || "Connection check failed";
        setTestResults((prev) => ({
          ...prev,
          [row.name]: {
            ok: false,
            ms,
            label: `Check failed · ${ms}ms`,
            detail,
          },
        }));
        enqueueSnackbar(`${row.displayName}: ${detail}`, { variant: "warning" });
      } finally {
        setTestingId(null);
      }
    },
    [testingId],
  );

  const theme = useTheme();
  const columnDefs = useMemo(() => {
    // Values in the table's secondary text (the theme's cell colour); values
    // that measure nothing (0, a dash, No calls) in tertiary, so rows with
    // real traffic stand out.
    const quiet = theme.palette.text.tertiary || theme.palette.text.disabled;
    const text = (base = {}, { figures = false } = {}) => ({
      cellStyle: (params) => {
        const shown = params.colDef?.valueFormatter
          ? params.colDef.valueFormatter(params)
          : params.value;
        return {
          ...TEXT_CELL,
          ...base,
          ...(figures && isQuietValue(shown) && { color: quiet }),
        };
      },
    });
    const figures = text({}, { figures: true });
    return [
      {
        colId: "provider",
        headerName: "Provider",
        field: "displayName",
        cellRenderer: ProviderCell,
        minWidth: 344,
        flex: 2,
      },
      {
        colId: "status",
        headerName: "Status (24 h)",
        field: "status",
        cellRenderer: StatusCell,
        minWidth: 156,
        flex: 0.8,
      },
      {
        colId: "endpoint",
        headerName: "Endpoint",
        valueGetter: ({ data }) => endpointLabel(data?.baseUrl),
        tooltipValueGetter: ({ value }) => value,
        minWidth: 220,
        flex: 1.6,
        ...text(MONO_CELL),
      },
      {
        colId: "format",
        headerName: "Format",
        field: "apiFormat",
        valueFormatter: ({ value }) => apiFormatLabel(value),
        minWidth: 92,
        maxWidth: 118,
        ...text(),
      },
      {
        colId: "models",
        headerName: "Models",
        valueGetter: ({ data }) => data?.models?.length ?? 0,
        ...NUMERIC,
        minWidth: 74,
        maxWidth: 92,
        ...figures,
      },
      {
        colId: "requests",
        headerName: "Requests (24 h)",
        field: "requests",
        valueFormatter: ({ value }) => formatCount(value),
        ...NUMERIC,
        minWidth: 120,
        maxWidth: 136,
        ...figures,
      },
      {
        colId: "latency",
        headerName: "Avg latency",
        field: "avgLatencyMs",
        valueFormatter: ({ value }) => formatLatency(value),
        ...NUMERIC,
        minWidth: 96,
        ...figures,
      },
      {
        colId: "errors",
        headerName: "Error rate",
        field: "errorRate",
        valueFormatter: ({ value }) => formatErrorRate(value),
        ...NUMERIC,
        minWidth: 90,
        ...figures,
      },
      {
        colId: "recentFailures",
        headerName: "Failures (5 min)",
        headerTooltip:
          "Recent failures: your organization's own calls to this provider in the last 5 minutes.",
        valueGetter: ({ data }) =>
          formatRecentFailures(data?.recentFailures, data?.recentCalls),
        minWidth: 124,
        maxWidth: 150,
        ...figures,
      },
      {
        colId: "actions",
        headerName: "",
        cellRenderer: ActionsCell,
        sortable: false,
        resizable: false,
        width: 56,
        minWidth: 56,
        maxWidth: 56,
        flex: 0,
        cellStyle: { paddingLeft: "12px" },
        pinned: isPhone ? undefined : "right",
      },
    ];
  }, [isPhone, theme]);

  const gridContext = useMemo(
    () => ({
      canWrite: Boolean(canWrite),
      testingId,
      testResults,
      onTest: handleTest,
      onOpen: handleOpen,
      onEdit: handleEdit,
      onRemove: handleRemove,
    }),
    [
      canWrite,
      testingId,
      testResults,
      handleTest,
      handleOpen,
      handleEdit,
      handleRemove,
    ],
  );

  const confirmRemove = () => {
    const target = removeTarget;
    const close = () => {
      setRemoveOpen(false);
      if (openId === target.id) setOpenId(null);
    };
    removeProvider.mutate(
      { gatewayId, name: target.name },
      {
        onSuccess: () => {
          enqueueSnackbar(`Provider "${target.displayName}" removed`, {
            variant: "success",
          });
          close();
        },
        onError: () => {
          enqueueSnackbar("Failed to remove provider", { variant: "error" });
        },
        onSettled: (_result, error) => {
          if (isSavedButNotApplied(error)) close();
        },
      },
    );
  };

  const isEmpty = !loading && Array.isArray(rows) && rows.length === 0;

  return (
    <>
      {isEmpty ? (
        <GatewayEmptyState
          icon="providers"
          title="No providers yet"
          description="Add a provider with your own API key to call its models through the gateway."
          actionLabel={canWrite ? "Add provider key" : undefined}
          onAction={canWrite ? onAdd : undefined}
        />
      ) : (
        <>
          <GatewayFilterBar
            search={search}
            onSearchChange={setSearch}
            searchPlaceholder="Search provider, endpoint or model"
            actions={
              <Typography typography="s2" color="text.secondary">
                Status, requests, latency and error rate: last 24 h, from your
                own requests
              </Typography>
            }
          />
          <Box
            sx={{ display: "flex", alignItems: "center", gap: 0.5, mt: -1 }}
          >
            <Typography
              typography="s2"
              color="text.secondary"
              data-testid="providers-status-rule-short"
            >
              {PROVIDER_STATUS_RULE_SHORT}
            </Typography>
            <Tooltip title={providerStatusRule({ managedOffered })}>
              <IconButton
                size="small"
                aria-label="How status is measured"
                data-testid="providers-status-rule"
                sx={{ color: "text.secondary" }}
              >
                <FaIcon name="info" size={14} />
              </IconButton>
            </Tooltip>
          </Box>
          <Alert
            severity="info"
            data-testid="providers-direct-call-notice"
            sx={{ py: 0.25, typography: "s2" }}
          >
            {DIRECT_PROVIDER_CALL_NOTICE}
          </Alert>
          {stacked && loading ? (
            <StackedCardsSkeleton />
          ) : stacked && !loading && shown && shown.length > 0 ? (
            <ProviderCards
              rows={shown}
              canWrite={Boolean(canWrite)}
              testingId={testingId}
              testResults={testResults}
              onTest={handleTest}
              onOpen={setOpenId}
              onEdit={handleEdit}
              onRemove={handleRemove}
            />
          ) : (
            <GatewayGrid
              rowData={shown}
              loading={loading}
              columnDefs={columnDefs}
              context={gridContext}
              stateKey="gateway-providers-v3"
              getRowId={(p) => p.data.id}
              onRowClicked={(event) => {
                if (fromControl(event)) return;
                setOpenId(event.data.id);
              }}
              rowHeight={ROW_HEIGHT}
              headerHeight={TABLE_HEADER_HEIGHT.default}
              domLayout="autoHeight"
              height="auto"
              rowStyle={{ cursor: "pointer" }}
              emptyState={{
                variant: "no-results",
                onAction: () => setSearch(""),
              }}
            />
          )}
        </>
      )}

      <ProviderDetailDrawer
        row={openRow}
        onClose={() => setOpenId(null)}
        canWrite={canWrite}
        onEdit={handleEdit}
        onRemove={handleRemove}
        orgProviders={orgProviders}
      />

      <ConfirmDialog
        open={removeOpen && Boolean(removeTarget)}
        onClose={() => setRemoveOpen(false)}
        onExited={() => setRemoveTarget(null)}
        title="Remove provider?"
        showClose
        message={
          removeTarget
            ? "Its stored key is deleted and its models stop routing once the gateway reloads; this cannot be undone."
            : ""
        }
        typeToConfirm={removeTarget?.displayName || ""}
        confirmLabel="Remove provider"
        confirmColor="error"
        isLoading={removeProvider.isPending}
        onConfirm={confirmRemove}
      />

      <AddProviderDialog
        open={Boolean(editTarget)}
        onClose={() => setEditTarget(null)}
        gatewayId={gatewayId}
        provider={editTarget}
      />
    </>
  );
}

ProviderList.propTypes = {
  rows: PropTypes.array,
  loading: PropTypes.bool,
  gatewayId: PropTypes.string,
  canWrite: PropTypes.bool,
  onAdd: PropTypes.func,
  managedOffered: PropTypes.bool,
  orgProviders: PropTypes.array,
};
