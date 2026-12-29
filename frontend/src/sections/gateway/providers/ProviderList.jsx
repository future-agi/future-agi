import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import IconButton from "@mui/material/IconButton";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { useTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";

import { useResponsive } from "src/hooks/use-responsive";
import { typography } from "src/theme/typography";
import { ROW_HEIGHT } from "src/theme/sizes";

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
import {
  formatProviderTestError,
  formatTestTime,
  isProviderTestLimit,
  summarizeProviderRowTestResult,
  useTestProviderCredential,
} from "./hooks/useTestProviderCredential";
import { fromControl } from "./grid-events";
import FaIcon from "./ui/FaIcon";
import { maskedKey } from "./maskedKey";
import { providerBrandFor, providerBrandSrc } from "./providerBrands";
import {
  endpointLabel,
  formatCount,
  formatErrorRate,
  formatLatency,
  formatRecentFailures,
  matchesProviderSearch,
  PROVIDER_STATUS,
  providerStatusRule,
} from "./provider-rows";
import { GATEWAY_MONO } from "../utils/fonts";
import { apiFormatLabel } from "./utils";

const CENTRED_CELL = { alignContent: "center" };
const CENTRED_COLUMNS = { cellStyle: CENTRED_CELL };
const CELL_BORDERS = 2;

// A grid cell's monospace text at the FA s2 token (cellStyle is plain CSS).
const MONO_CELL = {
  ...CENTRED_CELL,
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

// Provider brand logo, name, masked key preview, and shared surface badges.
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
        gap: 1.25,
        minWidth: 0,
        height: "100%",
        py: 0.75,
      }}
    >
      {src ? (
        <LogoMark
          name={data.displayName}
          src={src}
          size={30}
          framed
          surface={!brand?.darkSrc ? theme.palette.common.white : undefined}
          initials={brand?.initials}
        />
      ) : (
        <LogoMark name={data.displayName} size={30} framed />
      )}
      <Box
        sx={{
          minWidth: 0,
          flex: 1,
          display: "flex",
          flexDirection: "column",
          gap: 0.35,
          lineHeight: 1.2,
        }}
      >
        <Box
          sx={{ display: "flex", alignItems: "center", gap: 0.75, minWidth: 0 }}
        >
          <Typography
            typography="s1"
            fontWeight="fontWeightMedium"
            noWrap
            title={data.displayName}
          >
            {data.displayName}
          </Typography>
          <Typography
            component="span"
            typography="s3"
            color="text.secondary"
            sx={{
              px: 0.75,
              borderRadius: 0.5,
              bgcolor: "background.muted",
              border: "1px solid",
              borderColor: "divider",
              lineHeight: "16px",
              flexShrink: 0,
            }}
          >
            {preview}
          </Typography>
        </Box>
      </Box>
    </Box>
  );
}

ProviderCell.propTypes = { data: PropTypes.object.isRequired };

// The status the providers read derives from the org's own requests, plus any
// live connectivity probe result (e.g. Connected · XXms or Refused · XXms).
function StatusCell({ data, context }) {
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
        minHeight: ROW_HEIGHT.twoLine - CELL_BORDERS,
        py: 0.75,
        gap: 0.35,
      }}
    >
      {testResult ? (
        <Box
          component="span"
          data-testid={`test-result-${data.name}`}
          title={testResult.detail}
          sx={{ display: "flex", maxWidth: "100%" }}
        >
          <GatewayStatusChip
            tone={testResult.ok ? "healthy" : "error"}
            label={testResult.label}
          />
        </Box>
      ) : (
        <GatewayStatusChip tone={status.tone} label={status.label} />
      )}
      {data.statusReason && !testResult && (
        <Typography
          typography="s3"
          color="text.secondary"
          sx={{ maxWidth: "100%", lineHeight: 1.3, whiteSpace: "normal" }}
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

// Live Test, Details, Edit and Remove controls on each provider row.
function ActionsCell({ data, context }) {
  const stop = (fn) => (event) => {
    event.stopPropagation();
    fn(data);
  };
  const { canWrite, testingId, onTest, onOpen, onEdit, onRemove } = context;
  const testing = testingId === data.name;
  const credentialId = canWrite ? data?.config?.id : null;
  const testButton = (
    <Button
      size="small"
      variant="outlined"
      color="inherit"
      aria-label={`Test provider ${data.name}`}
      data-testid={`test-provider-${data.name}`}
      disabled={!canWrite || !credentialId || testing}
      onClick={stop(onTest)}
      sx={{
        minWidth: 0,
        px: 1,
        py: 0.25,
        lineHeight: 1.4,
        borderColor: "divider",
      }}
    >
      {testing ? <CircularProgress size={12} /> : "Test"}
    </Button>
  );

  const adminIcon = (label, icon, onClick) => {
    const button = (
      <IconButton
        size="small"
        aria-label={`${label} provider ${data.name}`}
        onClick={stop(onClick)}
        disabled={!canWrite}
      >
        <FaIcon name={icon} />
      </IconButton>
    );
    return canWrite ? (
      <Tooltip title={label}>{button}</Tooltip>
    ) : (
      <GatewayAdminOnly allowed={false}>{button}</GatewayAdminOnly>
    );
  };

  return (
    <Box
      data-row-controls=""
      sx={{ display: "flex", alignItems: "center", height: "100%", gap: 0.5 }}
    >
      {canWrite ? (
        <Tooltip
          title={
            credentialId
              ? "Verify live provider connectivity"
              : "Saved credential ID unavailable"
          }
        >
          <span>{testButton}</span>
        </Tooltip>
      ) : (
        <GatewayAdminOnly allowed={false}>{testButton}</GatewayAdminOnly>
      )}
      <Tooltip title="Details">
        <IconButton
          size="small"
          aria-label={`Details for provider ${data.name}`}
          onClick={stop(onOpen)}
        >
          <GatewayIcon name="external" size={14} />
        </IconButton>
      </Tooltip>
      {adminIcon("Edit", "edit", onEdit)}
      {adminIcon("Remove", "delete", onRemove)}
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

const NUMERIC = { type: "rightAligned", maxWidth: 160, minWidth: 86 };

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
  const { mutateAsync: testCredential } = useTestProviderCredential();
  const isPhone = useResponsive("down", "sm");
  // The actions sit at the end of each row, flush with its last column. Only
  // when the columns are wider than the table (they scroll sideways) are the
  // actions pinned right, so they stay in view.
  const [overflowing, setOverflowing] = useState(false);
  const measureOverflow = useCallback((event) => {
    const columns = event.api?.getColumns?.() || [];
    const needed = columns.reduce(
      (sum, column) => sum + (column.getColDef().minWidth || 0),
      0,
    );
    const available =
      event.clientWidth ?? event.api?.getHorizontalPixelRange?.()?.right;
    if (typeof available === "number" && available > 0)
      setOverflowing(needed > available);
  }, []);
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
      const credentialId = canWrite ? row?.config?.id : null;
      if (!credentialId || testingId) return;
      setTestingId(row.name);
      const started = performance.now();
      try {
        const result = await testCredential(credentialId);
        const ms = Math.max(1, Math.round(performance.now() - started));
        const summary = summarizeProviderRowTestResult(result, ms);
        setTestResults((prev) => ({
          ...prev,
          [row.name]: {
            ok: summary.ok,
            ms,
            label: summary.label,
            detail: summary.detail,
          },
        }));
        enqueueSnackbar(`${row.displayName}: ${summary.snackbar}`, {
          variant: summary.variant,
        });
      } catch (err) {
        const ms = Math.max(1, Math.round(performance.now() - started));
        const detail = formatProviderTestError(err);
        // Over the limit nothing was tested, so the row keeps what it says.
        if (!isProviderTestLimit(err))
          setTestResults((prev) => ({
            ...prev,
            [row.name]: {
              ok: false,
              ms,
              label: `Check failed · ${formatTestTime(ms)}`,
              detail,
            },
          }));
        enqueueSnackbar(`${row.displayName}: ${detail}`, {
          variant: "warning",
        });
      } finally {
        setTestingId(null);
      }
    },
    [canWrite, testingId, testCredential],
  );

  const columnDefs = useMemo(
    () => [
      {
        colId: "provider",
        headerName: "Provider",
        field: "displayName",
        cellRenderer: ProviderCell,
        minWidth: 180,
        flex: 2,
      },
      {
        colId: "status",
        headerName: "Status (24 h)",
        field: "status",
        cellRenderer: StatusCell,
        autoHeight: true,
        minWidth: 110,
        flex: 1.1,
      },
      {
        colId: "endpoint",
        headerName: "Endpoint",
        valueGetter: ({ data }) => endpointLabel(data?.baseUrl),
        minWidth: 110,
        flex: 1.3,
        cellStyle: MONO_CELL,
      },
      {
        colId: "format",
        headerName: "Format",
        field: "apiFormat",
        valueFormatter: ({ value }) => apiFormatLabel(value),
        minWidth: 76,
        maxWidth: 118,
      },
      {
        colId: "models",
        headerName: "Models",
        valueGetter: ({ data }) => data?.models?.length ?? 0,
        ...NUMERIC,
        minWidth: 64,
        maxWidth: 92,
      },
      {
        colId: "requests",
        headerName: "Requests (24 h)",
        headerTooltip:
          "Your organization's own requests to this provider, also those that failed here and that a fallback answered.",
        field: "requests",
        valueFormatter: ({ value }) => formatCount(value),
        ...NUMERIC,
        minWidth: 96,
      },
      {
        colId: "latency",
        headerName: "Avg latency",
        field: "avgLatencyMs",
        valueFormatter: ({ value }) => formatLatency(value),
        ...NUMERIC,
        minWidth: 84,
      },
      {
        colId: "errors",
        headerName: "Error rate",
        field: "errorRate",
        valueFormatter: ({ value }) => formatErrorRate(value),
        ...NUMERIC,
        minWidth: 78,
      },
      {
        colId: "recentFailures",
        headerName: "Recent failures (5 min)",
        headerTooltip:
          "Your organization's own calls to this provider in the last 5 minutes.",
        valueGetter: ({ data }) =>
          formatRecentFailures(data?.recentFailures, data?.recentCalls),
        ...NUMERIC,
        minWidth: 108,
      },
      {
        colId: "actions",
        headerName: "",
        cellRenderer: ActionsCell,
        sortable: false,
        resizable: false,
        width: 152,
        minWidth: 152,
        maxWidth: 152,
        flex: 0,
        cellStyle: { paddingLeft: "12px" },
        pinned: !isPhone && overflowing ? "right" : undefined,
      },
    ],
    [isPhone, overflowing],
  );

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

  // The table keeps its drawn cells when only its context changes, so a running
  // test and its result are drawn here.
  const gridApi = useRef(null);
  useEffect(() => {
    gridApi.current?.refreshCells?.({
      columns: ["status", "actions"],
      force: true,
    });
  }, [gridContext]);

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
          />
          <Typography typography="s2" color="text.secondary">
            {providerStatusRule({ managedOffered })}
          </Typography>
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
              defaultColDef={CENTRED_COLUMNS}
              context={gridContext}
              stateKey="gateway-providers-v2"
              getRowId={(p) => p.data.id}
              onRowClicked={(event) => {
                if (fromControl(event)) return;
                setOpenId(event.data.id);
              }}
              // More of the page follows below, so the list grows with its rows.
              height="auto"
              domLayout="autoHeight"
              rowHeight={ROW_HEIGHT.twoLine}
              onGridReady={(event) => {
                gridApi.current = event.api;
              }}
              onGridSizeChanged={measureOverflow}
              onFirstDataRendered={measureOverflow}
              scrollCue
              scrollCueAtPinned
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
            ? "This disables and hides the provider so its models stop routing once the gateway reloads."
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
