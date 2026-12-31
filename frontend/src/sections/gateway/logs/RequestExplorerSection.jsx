import React, {
  useCallback,
  useContext,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Navigate, useLocation, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Skeleton from "@mui/material/Skeleton";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import { ClosableDialog } from "src/components/custom-dialog";
import Divider from "@mui/material/Divider";
import FormControlLabel from "@mui/material/FormControlLabel";
import IconButton from "@mui/material/IconButton";
import Link from "@mui/material/Link";
import ListItemText from "@mui/material/ListItemText";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { visuallyHidden } from "@mui/utils";

import { useResponsive } from "src/hooks/use-responsive";
import useCardLayout from "../components/useCardLayout";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import axiosInstance, { endpoints } from "src/utils/axios";

import ConfirmDialog from "../components/ConfirmDialog";
import RequestLoggingOffBanner from "../components/RequestLoggingOffBanner";
import SegmentedFilter from "../components/SegmentedFilter";
import { GatewayFilterBar, GatewayPageFrame } from "../components/frame";
import { GatewayIcon } from "../shell/gateway-icons";
import useFilters from "./hooks/useFilters";
import RequestTable from "./RequestTable";
import RequestVolumeStrip from "./RequestVolumeStrip";
import RequestDetailDrawer from "./RequestDetailDrawer";
import FilterPanel from "./FilterPanel";
import CustomRangeDialog from "./CustomRangeDialog";
import CopyReference from "./CopyReference";
import useRequestColumns from "./columns/useRequestColumns";
import ColumnsPickerPopover from "./columns/ColumnsPickerPopover";
import { COLUMNS_POPOVER_ID } from "./columns/columnModel";
import {
  QUICK_FILTERS,
  activeQuickFilter,
  appliedFilterChips,
  hiddenQuickFilters,
  withQuickFilter,
} from "./filterChips";
import { GatewayContext } from "../context/GatewayContext";
import { useGatewayConfig } from "../providers/hooks/useGatewayConfig";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { useMCPStatus } from "../mcp/hooks/useMCPConfig";
import { toolCallFeatures } from "../mcp/hooks/useMCPToolCallFeatures";
import { isMCPRuntimeOff } from "../mcp/hooks/mcpRuntimeState";
import { keyProviderOptions } from "../keys/keyProviderOptions";
import {
  EXPORT_ROW_CAP,
  downloadLogExport,
  exportErrorMessage,
} from "./exportLogs";
import { requestLogQueryParams } from "./hooks/useRequestLogs";
import { useManagedModelsStatus } from "../models/hooks/useManagedModels";
import { isManagedMode } from "../utils/providerLabel";
import { localZoneName } from "./logDates";
import {
  MIN_LOG_SEARCH_LENGTH,
  REQUEST_TIME_WINDOWS,
  activeTimeWindow,
  withTimeWindow,
} from "./explorerFilters";
import {
  cleanQuery,
  deleteSavedView,
  loadSavedViews,
  saveView,
} from "./savedViews";

// The Logs page: model requests, and tool calls the gateway refused, newest
// first, in one dense grid (every tool call is in MCP > Tool calls). Filters
// live in the URL (so a filtered view is a link), the open request too
// (?log=<id>). Auto-refresh polls the newest page; there is no streaming
// endpoint, so it is named for what it does.

const AUTO_REFRESH_KEY = "gateway-logs:auto-refresh";
const AUTO_REFRESH_MS = 10000;
const MCP_TOOL_CALLS_HREF = `${paths.dashboard.gateway.mcp}?tab=calls&sub=log`;

function readAutoRefresh() {
  try {
    return window.localStorage.getItem(AUTO_REFRESH_KEY) === "on";
  } catch {
    return false;
  }
}

function writeAutoRefresh(on) {
  try {
    window.localStorage.setItem(AUTO_REFRESH_KEY, on ? "on" : "off");
  } catch {
    // A preference that cannot be kept is not an error.
  }
}

// A toolbar button's label never breaks onto a second line.
const TOOLBAR_BUTTON_SX = { whiteSpace: "nowrap", flexShrink: 0 };

function SavedFilters({ query, onApply }) {
  const [anchor, setAnchor] = useState(null);
  const [views, setViews] = useState(loadSavedViews);
  const [naming, setNaming] = useState(false);
  const [name, setName] = useState("");
  // The saved filter a Delete asked to delete, until the user confirms.
  const [deleting, setDeleting] = useState(null);
  const [replacing, setReplacing] = useState(null);
  // Failed edits are visit-only overlays, never a snapshot to write back over
  // another tab's saved filters. A null query is a visit-only deletion.
  const [pendingChanges, setPendingChanges] = useState([]);
  const notSaved = pendingChanges.length > 0;
  const current = cleanQuery(query);

  const close = () => setAnchor(null);
  const withPendingChanges = (storedViews, changes = pendingChanges) => {
    const next = new Map(storedViews.map((view) => [view.name, view]));
    changes.forEach((change) => {
      if (change.query === null) next.delete(change.name);
      else next.set(change.name, change);
    });
    return [...next.values()];
  };
  const applyReceipt = (receipt, change) => {
    const pending = pendingChanges.filter((view) => view.name !== change.name);
    if (!receipt.persisted) pending.push(change);
    setPendingChanges(pending);
    setViews(withPendingChanges(receipt.views, pending));
    return receipt.persisted;
  };
  const persist = (entry, confirmed = false) => {
    // Read when Save/Enter or Replace is clicked, not when a dialog opened.
    const latest = loadSavedViews();
    const visible = withPendingChanges(latest);
    setViews(visible);
    if (
      !confirmed &&
      [...latest, ...visible].some((view) => view.name === entry.name)
    ) {
      setReplacing(entry);
      return;
    }
    if (applyReceipt(saveView(entry.name, entry.query, latest), entry)) {
      enqueueSnackbar(`Saved "${entry.name}" in this browser`, {
        variant: "success",
      });
    }
    setReplacing(null);
  };
  const save = () => {
    const entry = { name: name.trim(), query: current };
    if (!entry.name) return;
    setNaming(false);
    setName("");
    persist(entry);
  };

  return (
    <>
      <Button
        variant="outlined"
        startIcon={<GatewayIcon name="bookmark" size={16} />}
        onClick={(event) => {
          setViews(withPendingChanges(loadSavedViews()));
          setAnchor(event.currentTarget);
        }}
        aria-label="Saved filters"
        aria-haspopup="menu"
        aria-expanded={Boolean(anchor)}
        sx={TOOLBAR_BUTTON_SX}
      >
        {/* On a phone the three toolbar buttons share one row. */}
        <Box component="span" sx={{ display: { xs: "none", sm: "inline" } }}>
          Saved filters
        </Box>
        <Box component="span" sx={{ display: { xs: "inline", sm: "none" } }}>
          Saved
        </Box>
      </Button>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        MenuListProps={{ dense: true, sx: { minWidth: 260 } }}
      >
        <Typography
          typography="s2"
          color="text.secondary"
          sx={{ px: 2, py: 0.75, display: "block" }}
        >
          {notSaved ? "Filters for this visit" : "Saved in this browser"}
        </Typography>
        {views.length === 0 && (
          <Typography
            typography="s2"
            color="text.disabled"
            sx={{ px: 2, pb: 1, display: "block" }}
          >
            No saved filters
          </Typography>
        )}
        {views.map((view) => (
          <MenuItem
            key={view.name}
            onClick={() => {
              onApply(view.query);
              close();
            }}
            selected={view.query === current && current !== ""}
          >
            <ListItemText primary={view.name} />
            <IconButton
              size="small"
              edge="end"
              aria-label={`Delete saved filter ${view.name}`}
              onClick={(event) => {
                event.stopPropagation();
                close();
                setDeleting(view.name);
              }}
            >
              <GatewayIcon name="trash" size={14} />
            </IconButton>
          </MenuItem>
        ))}
        <Divider />
        <MenuItem
          disabled={current === ""}
          onClick={() => {
            close();
            setNaming(true);
          }}
        >
          <ListItemText primary="Save current filters" />
        </MenuItem>
      </Menu>
      <ClosableDialog
        open={naming}
        onClose={() => setNaming(false)}
        maxWidth="xs"
        fullWidth
      >
        <DialogTitle>Save filters</DialogTitle>
        <DialogContent>
          <TextField
            autoFocus
            fullWidth
            size="small"
            label="Name"
            value={name}
            onChange={(event) => setName(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && name.trim()) save();
            }}
            helperText="Kept in this browser only."
            sx={{ mt: 1 }}
          />
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setNaming(false)}>Cancel</Button>
          <Button
            variant="contained"
            color="primary"
            disabled={!name.trim()}
            onClick={save}
          >
            Save
          </Button>
        </DialogActions>
      </ClosableDialog>
      {notSaved && (
        <Alert severity="warning" sx={{ flexBasis: "100%" }}>
          Not saved in this browser, so reloading may restore the previous
          filters. To keep them, apply a view and use Copy view link.
        </Alert>
      )}
      <ConfirmDialog
        open={replacing !== null}
        onClose={() => setReplacing(null)}
        title={`Replace saved filter ${replacing?.name || ""}?`}
        message="Its filters in this browser are replaced with the current ones."
        confirmLabel="Replace"
        confirmColor="primary"
        showClose
        onConfirm={() => persist(replacing, true)}
      />
      <ConfirmDialog
        open={deleting !== null}
        onClose={() => setDeleting(null)}
        title={`Delete saved filter ${deleting ?? ""}?`}
        message="It is removed from this browser. The requests it matched are not changed."
        confirmLabel="Delete filter"
        confirmColor="error"
        showClose
        onConfirm={() => {
          applyReceipt(deleteSavedView(deleting), {
            name: deleting,
            query: null,
          });
          setDeleting(null);
        }}
      />
    </>
  );
}

SavedFilters.propTypes = {
  query: PropTypes.string.isRequired,
  onApply: PropTypes.func.isRequired,
};

// URL keys that shape the table without filtering it.
const NON_FILTER_KEYS = new Set(["view", "page", "pageSize", "sort"]);

function hasFilters(filters) {
  return Object.entries(filters).some(([key, value]) => {
    if (NON_FILTER_KEYS.has(key) || value === undefined || value === "") {
      return false;
    }
    return key === "search"
      ? String(value).trim().length >= MIN_LOG_SEARCH_LENGTH
      : true;
  });
}

const formatCount = (n) => Number(n).toLocaleString("en-US");

function countSentence(count) {
  if (count.state === "loading") return null;
  if (count.state === "error") {
    return `The matching requests could not be counted (${count.message}). The download stops at ${formatCount(EXPORT_ROW_CAP)} rows.`;
  }
  if (count.n === 0) {
    return "No requests match these filters, so there is nothing to export.";
  }
  if (count.n > EXPORT_ROW_CAP) {
    return `${formatCount(count.n)} requests match. An export holds at most ${formatCount(EXPORT_ROW_CAP)} rows, so this one holds the first ${formatCount(EXPORT_ROW_CAP)} in the table's order. Narrow the filters (a date range, for example) to export the rest.`;
  }
  return count.n === 1
    ? "1 request will be exported."
    : `${formatCount(count.n)} requests will be exported.`;
}

// Counts what the table's query matches (the list's count, one row), states
// the scope and the cap, then downloads exactly the table's query: its
// filters, search and order. A refusal shows the server's message here.
function ExportDialog({ format, filters, onClose }) {
  const open = Boolean(format);
  // Keyed by value: the page passes a new filters object on every render,
  // and the count should run once per query, not once per render.
  const paramsKey = JSON.stringify(requestLogQueryParams(filters));
  const params = useMemo(() => JSON.parse(paramsKey), [paramsKey]);
  const [count, setCount] = useState({ state: "loading" });
  const [downloading, setDownloading] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!open) return undefined;
    let cancelled = false;
    setCount({ state: "loading" });
    setError("");
    axiosInstance
      .get(endpoints.gateway.requestLogs, {
        params: { ...params, page: 1, limit: 1 },
      })
      .then((res) => {
        if (cancelled) return;
        const n = Number(res?.data?.result?.count ?? res?.data?.count);
        setCount(
          Number.isFinite(n)
            ? { state: "ok", n }
            : { state: "error", message: "the server sent no count" },
        );
      })
      .catch((err) => {
        if (cancelled) return;
        setCount({
          state: "error",
          message: err?.message || "the request failed",
        });
      });
    return () => {
      cancelled = true;
    };
  }, [open, params]);

  const handleDownload = async () => {
    setDownloading(true);
    setError("");
    try {
      await downloadLogExport(filters, format);
      onClose();
    } catch (err) {
      setError(await exportErrorMessage(err));
    } finally {
      setDownloading(false);
    }
  };

  const filtered = hasFilters(filters);
  const order =
    (filters.sort || "-started_at") === "-started_at"
      ? "newest first"
      : "in the table's order";
  const nothingToExport = count.state === "ok" && count.n === 0;

  return (
    <ClosableDialog open={open} onClose={onClose} maxWidth="sm" fullWidth>
      <DialogTitle>Export {String(format || "").toUpperCase()}</DialogTitle>
      <DialogContent>
        <Stack spacing={1.5}>
          <Typography variant="body2">
            {filtered
              ? "The export holds the requests that match the table's filters and search, in the table's order."
              : `No filters are set: the export holds every request the table lists, ${order}.`}
          </Typography>
          {count.state === "loading" ? (
            <Box role="status" aria-label="Counting the matching requests">
              <Skeleton width="60%" />
            </Box>
          ) : (
            <Typography typography="s1">{countSentence(count)}</Typography>
          )}
          <Typography variant="caption" color="text.secondary">
            The file holds every column the table can show, hidden ones too, and
            the name and ID of each request&apos;s API key. Times in the file are
            in UTC.
          </Typography>
          {error && <Alert severity="error">{error}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button
          variant="contained"
          color="primary"
          onClick={handleDownload}
          disabled={count.state === "loading" || nothingToExport || downloading}
        >
          {downloading ? "Downloading..." : "Download"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

ExportDialog.propTypes = {
  format: PropTypes.oneOf(["csv", "json", null]),
  filters: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};

// Export: the menu picks the format; the dialog says what the file will
// hold before anything downloads.
function ExportMenu({ filters }) {
  const [anchor, setAnchor] = useState(null);
  const [format, setFormat] = useState(null);
  const pick = (next) => {
    setAnchor(null);
    setFormat(next);
  };
  return (
    <>
      <Button
        variant="outlined"
        startIcon={<GatewayIcon name="download" size={16} />}
        onClick={(event) => setAnchor(event.currentTarget)}
        aria-haspopup="menu"
      >
        Export
      </Button>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        MenuListProps={{ dense: true }}
      >
        <MenuItem onClick={() => pick("csv")}>Export CSV</MenuItem>
        <MenuItem onClick={() => pick("json")}>Export JSON</MenuItem>
      </Menu>
      <ExportDialog
        format={format}
        filters={filters}
        onClose={() => setFormat(null)}
      />
    </>
  );
}

ExportMenu.propTypes = { filters: PropTypes.object.isRequired };

const RequestExplorerSection = () => {
  const location = useLocation();
  const phone = useResponsive("down", "sm");
  // Below 640 px the list is cards, which show no chosen columns.
  const cards = useCardLayout();
  const [searchParams, setSearchParams] = useSearchParams();
  const { filters, setFilter, setFilters, clearFilters } = useFilters();
  const queryClient = useQueryClient();

  // The open request is in the URL, not a filter of the list.
  const { log: openLogId, ...listFilters } = filters;

  const [filterPanelOpen, setFilterPanelOpen] = useState(false);
  const [customRangeOpen, setCustomRangeOpen] = useState(false);
  const gatewayId = useContext(GatewayContext)?.gatewayId;
  // Guardrails and Cache hits are offered only where the gateway runs them.
  const gatewayConfig = useGatewayConfig(gatewayId, {
    meta: { errorHandled: true },
  });
  // Only link to MCP > Tool calls when the tool-call explorer is available.
  const mcpStatus = useMCPStatus(gatewayId);
  const { canEdit } = useGatewayAdmin();
  const toolCallsAvailable =
    Boolean(gatewayId) &&
    !isMCPRuntimeOff(mcpStatus.data) &&
    toolCallFeatures(mcpStatus).explorer;
  const hiddenQuick = hiddenQuickFilters(gatewayConfig);
  // The providers the Filters panel offers to pick: the gateway's own, as
  // the Providers page lists them.
  const configuredProviders = gatewayConfig?.data?.providers;
  const providerOptions = useMemo(
    () =>
      keyProviderOptions({
        providers: configuredProviders,
        futureAgiOffered: false,
      }).options,
    [configuredProviders],
  );
  // Whether this deployment offers managed models, for the Filters panel's
  // Provider and Billing mode fields and the Columns picker's managed-only
  // columns (the AI Gateway rail has usually read it already), and false
  // until it says so.
  const managedStatus = useManagedModelsStatus();
  const managedOffered = managedStatus.data?.available === true;
  // Whether a row the table lists is a managed call (its billing mode, as the
  // Provider cell names it "Future AGI managed"): the panel then offers that
  // provider even where managed models are not offered.
  const [managedLogged, setManagedLogged] = useState(false);
  const [pageRows, setPageRows] = useState({ ids: [], ready: false });
  const [listEmpty, setListEmpty] = useState(false);
  const handleResults = useCallback((results, state) => {
    setManagedLogged(
      Array.isArray(results) &&
        results.some((row) => isManagedMode(row?.billing_mode)),
    );
    const ids = Array.isArray(results)
      ? results.filter((row) => row?.id != null).map((row) => String(row.id))
      : [];
    setPageRows({ ...state, ids });
    // Whether the last list that loaded was empty; kept while the next one
    // loads, so the volume chart does not flash in and out.
    if (state?.ready) setListEmpty(ids.length === 0);
  }, []);
  const pageReady =
    pageRows.ready && pageRows.queryKey === JSON.stringify(listFilters);
  const selectedIndex = pageReady
    ? pageRows.ids.indexOf(String(openLogId))
    : -1;
  const navigation = {
    ready: Boolean(pageReady),
    position: selectedIndex >= 0 ? selectedIndex + 1 : null,
    count: pageRows.ids.length,
    previousId: selectedIndex > 0 ? pageRows.ids[selectedIndex - 1] : null,
    nextId: selectedIndex >= 0 ? pageRows.ids[selectedIndex + 1] || null : null,
  };
  const [columnsAnchor, setColumnsAnchor] = useState(null);
  const appliedSearch = filters.search || "";
  const [searchValue, setSearchValue] = useState(appliedSearch);
  const searchHintId = useId();
  const searchLength = searchValue.trim().length;
  const shortSearch = searchLength > 0 && searchLength < MIN_LOG_SEARCH_LENGTH;
  const searchToApply = shortSearch ? null : searchLength ? searchValue : "";
  const searchHint = shortSearch
    ? appliedSearch.trim().length >= MIN_LOG_SEARCH_LENGTH
      ? "Enter at least 2 characters to replace the current search."
      : "Enter at least 2 characters to search."
    : "";
  const clearViewFilters = () => {
    setSearchValue("");
    clearFilters();
  };
  const [autoRefresh, setAutoRefresh] = useState(readAutoRefresh);
  const [copyFeedback, setCopyFeedback] = useState(null);
  const latestCopy = useRef(0);
  const viewCopyFeedback =
    copyFeedback?.view === location.key ? copyFeedback : null;

  // Credential type is offered only while this deployment makes managed
  // models available. Historical rows do not enable it.
  const requestColumns = useRequestColumns({
    enabled: true,
    managed: managedOffered,
  });

  // Only applied searches belong in the URL; keep an incomplete draft local.
  useEffect(() => {
    if (searchToApply == null || searchToApply === appliedSearch)
      return undefined;
    const timer = setTimeout(() => {
      setFilters({
        ...filters,
        search: searchToApply || undefined,
        page: undefined,
      });
    }, 300);
    return () => clearTimeout(timer);
  }, [appliedSearch, searchToApply, filters, setFilters]);

  useEffect(() => {
    setSearchValue(appliedSearch);
  }, [appliedSearch]);

  const quick = activeQuickFilter(listFilters);
  const timeWindow = activeTimeWindow(listFilters);
  // A From or To that is not one of the Last … windows: Custom is the choice.
  const customRange =
    timeWindow == null &&
    Boolean(listFilters.startedAfter || listFilters.startedBefore);
  const chips = useMemo(() => appliedFilterChips(listFilters), [listFilters]);
  // A start another filter needs (useFilters withRequiredStart), not one the
  // user chose: its chip says so by having nothing to remove.
  const requiredStart =
    Boolean(listFilters.startedAfter) && !searchParams.get("started_after");

  const page = parseInt(listFilters.page, 10) || 1;
  const newestFirst = !listFilters.sort || listFilters.sort === "-started_at";
  const canAutoRefresh =
    page === 1 && newestFirst && filters.view !== "sessions";
  const [refreshTick, setRefreshTick] = useState(0);
  const matchingKey = JSON.stringify(requestLogQueryParams(listFilters));
  // A query change or the single refresh tick deliberately samples the clock.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const volumeNow = useMemo(() => Date.now(), [refreshTick, matchingKey]);
  const fixedVolumeEnd = Boolean(listFilters.startedBefore);
  const refresh = useCallback(() => {
    // Coalesce ticks while the current reads run. Advancing the volume key or
    // restarting a list read every 10 seconds would starve slower responses.
    // Inactive queries from previous filters must not hold up this view.
    if (queryClient.isFetching({ queryKey: ["requestLogs"], type: "active" })) {
      return;
    }
    setRefreshTick((tick) => tick + 1);
    // Unbounded volume gets a new clock/key on this same tick. Do not also
    // refetch its previous window. Fixed snapshots refetch their existing key.
    queryClient.invalidateQueries(
      {
        queryKey: ["requestLogs"],
        predicate: (query) => query.queryKey[1] !== "volume" || fixedVolumeEnd,
      },
      { cancelRefetch: false },
    );
  }, [queryClient, fixedVolumeEnd]);
  useEffect(() => {
    if (!autoRefresh || !canAutoRefresh) return undefined;
    const timer = setInterval(() => {
      if (document.visibilityState !== "hidden") refresh();
    }, AUTO_REFRESH_MS);
    return () => clearInterval(timer);
  }, [autoRefresh, canAutoRefresh, refresh]);

  // Retry the current view's failed reads together, including a failed
  // volume window. Leave ongoing and successful reads alone.
  const retryRefresh = useCallback(
    () =>
      queryClient.refetchQueries(
        {
          queryKey: ["requestLogs"],
          type: "active",
          predicate: (query) => query.state.status === "error",
        },
        { cancelRefetch: false },
      ),
    [queryClient],
  );

  const copyView = async () => {
    const copyToken = ++latestCopy.current;
    const notify = (message, variant) => {
      if (copyToken !== latestCopy.current) return;
      if (phone) setCopyFeedback({ view: location.key, message, variant });
      else enqueueSnackbar(message, { variant });
    };
    try {
      await navigator.clipboard.writeText(
        `${window.location.origin}${location.pathname}${location.search}`,
      );
      notify("View link copied", "success");
    } catch {
      notify(
        "Could not copy the link. Copy the address from your browser.",
        "warning",
      );
    }
  };

  // Each quick filter swaps only the quick-filter keys; All removes them and
  // keeps the rest of the view (a key or session, search, time range). Clear
  // all is the full reset.
  const handleQuick = useCallback(
    (q) => setFilters(withQuickFilter(listFilters, q)),
    [listFilters, setFilters],
  );

  const handleApplyFilters = useCallback(
    (next) => {
      setFilters(next);
      setFilterPanelOpen(false);
    },
    [setFilters],
  );

  const openLog = useCallback(
    (id) => setFilter("log", id || undefined),
    [setFilter],
  );

  // Jump over the toolbar to the first request in either list layout.
  const gridApi = useRef(null);
  const cardsRef = useRef(null);
  const onGridReady = useCallback((event) => {
    gridApi.current = event.api;
  }, []);
  const focusFirstRow = useCallback(() => {
    if (cards) {
      cardsRef.current?.querySelector('[role="list"] [role="button"]')?.focus();
      return;
    }
    const api = gridApi.current;
    if (!api || api.isDestroyed?.()) return;
    const [first] = api.getAllDisplayedColumns?.() || [];
    if (!first || !api.getDisplayedRowCount()) return;
    api.ensureIndexVisible(0);
    api.setFocusedCell(0, first);
  }, [cards]);

  if (filters.view === "sessions") {
    // The old Requests | Sessions tab: sessions have their own page.
    return <Navigate to={paths.dashboard.gateway.sessions} replace />;
  }

  return (
    <GatewayPageFrame
      title="Request logs"
      skipLink={{
        label: "Skip to the request list",
        onActivate: focusFirstRow,
      }}
      description={
        <>
          Model requests, and tool calls the gateway refused.
          {toolCallsAvailable && (
            <>
              {" "}
              {canEdit
                ? "Every tool call is in the"
                : "Your own tool calls are in the"}{" "}
              <Link
                color="text.link"
                component={RouterLink}
                href={MCP_TOOL_CALLS_HREF}
                underline="hover"
              >
                Call log
              </Link>
              .
            </>
          )}{" "}
          Times are in {localZoneName()}.
        </>
      }
      actions={
        <>
          <Tooltip
            title={
              !canAutoRefresh
                ? "Auto-refresh follows the newest requests: page 1, newest first"
                : fixedVolumeEnd
                  ? "Reloads this time range every 10 seconds. The range has a fixed end, so newer requests do not appear. Remove the To filter to follow new requests."
                  : "Reloads the newest requests every 10 seconds"
            }
          >
            <FormControlLabel
              sx={{
                mr: 0.5,
                "& .MuiFormControlLabel-label": { typography: "s1" },
              }}
              control={
                <Switch
                  size="small"
                  checked={autoRefresh && canAutoRefresh}
                  disabled={!canAutoRefresh}
                  onChange={(event) => {
                    setAutoRefresh(event.target.checked);
                    writeAutoRefresh(event.target.checked);
                  }}
                  inputProps={{
                    role: "switch",
                    "aria-label": "Auto-refresh every 10 seconds",
                  }}
                />
              }
              label="Auto-refresh"
            />
          </Tooltip>
          <Tooltip title="Refresh">
            <IconButton size="small" aria-label="Refresh" onClick={refresh}>
              <GatewayIcon name="refresh" size={16} />
            </IconButton>
          </Tooltip>

          <Button
            variant="outlined"
            onClick={copyView}
            sx={phone ? { minHeight: 44 } : undefined}
          >
            Copy view link
          </Button>

          <ExportMenu filters={listFilters} />
        </>
      }
    >
      <RequestLoggingOffBanner
        logging={gatewayConfig?.data?.logging}
        storageMode={gatewayConfig?.data?.gateway_log_storage_mode}
        sx={{ mb: 2 }}
      />
      {phone && (
        <Typography
          role="status"
          typography="s1"
          color={
            viewCopyFeedback?.variant === "warning"
              ? "warning.dark"
              : "text.secondary"
          }
          sx={viewCopyFeedback ? undefined : visuallyHidden}
        >
          {viewCopyFeedback?.message}
        </Typography>
      )}
      <GatewayFilterBar
        search={searchValue}
        onSearchChange={setSearchValue}
        searchPlaceholder="Search model, provider, request id, error"
        searchDescriptionId={searchHintId}
        actions={
          <>
            <SavedFilters
              query={searchParams.toString()}
              onApply={(query) => setSearchParams(new URLSearchParams(query))}
            />
            <Button
              variant="outlined"
              startIcon={<GatewayIcon name="filter" size={16} />}
              onClick={() => setFilterPanelOpen(true)}
              sx={TOOLBAR_BUTTON_SX}
            >
              Filters
            </Button>
            {!cards && (
              <Button
                variant="outlined"
                startIcon={<GatewayIcon name="columns" size={16} />}
                onClick={(event) => setColumnsAnchor(event.currentTarget)}
                // Edits need the user/org storage key to be saved.
                disabled={!requestColumns.storageKey}
                aria-haspopup="dialog"
                aria-expanded={Boolean(columnsAnchor)}
                aria-controls={columnsAnchor ? COLUMNS_POPOVER_ID : undefined}
                sx={TOOLBAR_BUTTON_SX}
              >
                Columns
              </Button>
            )}
          </>
        }
      >
        <Box
          data-testid={phone ? "logs-compact-filters" : undefined}
          sx={
            phone
              ? {
                  display: "flex",
                  flexWrap: "nowrap",
                  alignItems: "center",
                  gap: 0.75,
                  width: "100%",
                  minWidth: 0,
                  // The two selects share the row; Custom keeps its width.
                  "& > .MuiInputBase-root, & > span": {
                    flex: "1 1 0",
                    minWidth: 0,
                  },
                  "& > span .MuiInputBase-root": { width: "100%" },
                  "& > .MuiButton-root": { flexShrink: 0 },
                }
              : { display: "contents" }
          }
        >
          <SegmentedFilter
            aria-label="Quick filters"
            value={quick ?? ""}
            options={QUICK_FILTERS.map((q) => {
              // A feature the gateway does not run says so, and cannot be
              // picked (it could match nothing).
              const off = hiddenQuick.has(q.key) && quick !== q.key;
              return {
                value: q.key,
                label: off
                  ? `${q.key === "cache" ? "Cache" : "Guardrails"} off`
                  : q.label,
                disabled: off,
              };
            })}
            onChange={(key) =>
              handleQuick(QUICK_FILTERS.find((q) => q.key === key))
            }
          />
          <Box
            sx={{
              display: phone ? "contents" : "flex",
              alignItems: "center",
              flexWrap: "wrap",
              gap: 0.75,
            }}
          >
            {!phone && (
              <Typography
                typography="s2"
                color="text.secondary"
                title="A fixed time window ending now"
              >
                Time range
              </Typography>
            )}
            <Box component="span" sx={{ display: "inline-flex" }}>
              <SegmentedFilter
                aria-label="Time range"
                value={timeWindow == null ? "" : String(timeWindow)}
                options={REQUEST_TIME_WINDOWS.map(({ label, minutes }) => ({
                  value: String(minutes),
                  label,
                }))}
                onChange={(minutes) =>
                  setFilters(withTimeWindow(filters, Number(minutes)))
                }
              />
            </Box>
            <Button
              variant="outlined"
              aria-pressed={customRange}
              onClick={() => setCustomRangeOpen(true)}
              sx={{
                ...TOOLBAR_BUTTON_SX,
                borderColor: "border.default",
                color: customRange ? "primary.main" : "text.primary",
                bgcolor: customRange ? "action.selected" : "transparent",
              }}
            >
              Custom
            </Button>
          </Box>
        </Box>
      </GatewayFilterBar>
      <Typography
        id={searchHintId}
        component="p"
        role="status"
        typography="s2"
        color="text.secondary"
        sx={{ m: 0, ...(searchHint ? {} : { position: "absolute" }) }}
      >
        {searchHint}
      </Typography>

      {chips.length > 0 && (
        <Box
          component="ul"
          aria-label="Applied filters"
          sx={{
            display: "flex",
            flexWrap: "wrap",
            gap: 0.75,
            m: 0,
            p: 0,
            listStyle: "none",
            alignItems: "center",
          }}
        >
          {chips.map((chip) => (
            <Box
              component="li"
              key={chip.key}
              sx={{ display: "inline-flex", alignItems: "center", gap: 0.25 }}
            >
              <Chip
                size="small"
                variant="outlined"
                label={chip.label}
                onDelete={
                  requiredStart && chip.key === "startedAfter"
                    ? undefined
                    : () =>
                        setFilters({
                          ...listFilters,
                          [chip.key]: undefined,
                          // Not left behind when the filter it is for goes.
                          ...(requiredStart && { startedAfter: undefined }),
                          page: undefined,
                        })
                }
                deleteIcon={
                  <Box
                    component="span"
                    role="button"
                    aria-label={`Remove ${chip.label}`}
                    sx={{ display: "inline-flex" }}
                  >
                    <GatewayIcon name="close" size={12} />
                  </Box>
                }
              />
              {chip.reference && (
                <CopyReference
                  value={chip.reference.value}
                  noun={chip.reference.noun}
                  compact
                />
              )}
            </Box>
          ))}
          <Box component="li">
            <Button variant="outlined" onClick={clearViewFilters}>
              Clear all
            </Button>
          </Box>
        </Box>
      )}

      {/* One failure, one notice: while the list cannot be read its tile
          says so, and the volume chart is not shown with a second error.
          An empty list is one tile too (D2): no empty chart above it. */}
      {!pageRows.failed && !listEmpty && (
        <RequestVolumeStrip filters={listFilters} now={volumeNow} />
      )}

      <ColumnsPickerPopover
        anchorEl={columnsAnchor}
        open={Boolean(columnsAnchor)}
        onClose={() => setColumnsAnchor(null)}
        entries={requestColumns.pickerEntries}
        stale={requestColumns.stale}
        visibleCount={requestColumns.visibleCount}
        totalCount={requestColumns.totalCount}
        atCap={requestColumns.atCap}
        declarationStatus={requestColumns.declarationStatus}
        declarationsAvailable={requestColumns.declarationsAvailable}
        declarationsFetching={requestColumns.declarationsFetching}
        reservedDeclared={requestColumns.reservedDeclared}
        unavailableCustomCount={requestColumns.unavailableCustomCount}
        onToggle={requestColumns.toggle}
        onMove={requestColumns.move}
        onRemove={requestColumns.remove}
        onReset={requestColumns.reset}
        onRetryDeclarations={requestColumns.retryDeclarations}
      />

      <RequestTable
        filters={listFilters}
        setFilter={setFilter}
        setFilters={setFilters}
        onSelectLog={openLog}
        onClearFilters={clearViewFilters}
        onRetryRefresh={retryRefresh}
        columns={requestColumns.columns}
        onGridReady={onGridReady}
        cardsRef={cardsRef}
        onResults={handleResults}
        refetchInterval={false}
      />

      <RequestDetailDrawer
        logId={openLogId || null}
        open={Boolean(openLogId)}
        onClose={() => openLog(null)}
        navigation={navigation}
        onNavigate={openLog}
      />

      <CustomRangeDialog
        open={customRangeOpen}
        filters={listFilters}
        onClose={() => setCustomRangeOpen(false)}
        onApply={(next) => {
          setFilters(next);
          setCustomRangeOpen(false);
        }}
      />

      <FilterPanel
        open={filterPanelOpen}
        onClose={() => setFilterPanelOpen(false)}
        filters={listFilters}
        onApply={handleApplyFilters}
        managedOffered={managedOffered}
        managedLogged={managedLogged}
        providerOptions={providerOptions}
        hideCacheHits={hiddenQuick.has("cache")}
        hideGuardrails={hiddenQuick.has("guardrails")}
      />
    </GatewayPageFrame>
  );
};

export default RequestExplorerSection;
