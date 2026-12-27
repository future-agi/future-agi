/* eslint-disable no-restricted-syntax -- ds: data colours (avatar palette) */
import { Avatar, Box, Button, Chip, Link, Typography } from "@mui/material";
import PropTypes from "prop-types";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { enqueueSnackbar } from "notistack";
import { useQuery } from "@tanstack/react-query";
import { formatDistanceToNow } from "date-fns";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Iconify from "src/components/iconify";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import ListToolbar from "src/components/list-toolbar";
import { DataTable, DataTablePagination } from "src/components/data-table";
import { useDebounce } from "src/hooks/use-debounce";
import {
  getStorage,
  setStorage,
  removeStorage,
} from "src/hooks/use-local-storage";
import { useNavigate } from "react-router";
import { Link as RouterLink } from "react-router-dom";
import axios, { endpoints } from "src/utils/axios";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

import {
  useBulkDeleteEvals,
  useEvalsList,
  useEvalsListCharts,
} from "../hooks/useEvalsList";
import BulkActionsBar from "./BulkActionsBar";
import BulkDeleteDialog from "./BulkDeleteDialog";
import AddGroupDrawer from "../Groups/AddGroupDrawer";
import DisplayOptionsPopover, {
  DEFAULT_COLUMN_ORDER,
} from "./DisplayOptionsPopover";
import { ObjectFilterPanel } from "src/components/filter";
import EvalTypeBadge from "./EvalTypeBadge";
import VolumeBarChart from "src/sections/project/VolumeBarChart";
import ErrorRateSparkline from "./ErrorRateSparkline";
import ListLoadError from "src/sections/common/ux/ListLoadError";
import { EVAL_TAGS, TAG_LOOKUP } from "../constant";
import TierFilterChips from "./TierFilterChips";
import { toggleTierFilterTags } from "../evalCatalogTiers";

// ── TagsCell ──
// Renders tags in a single non-wrapping row, showing as many as fit in
// the available cell width. Overflow collapses into a `+N` chip with a
// CustomTooltip listing the hidden tag labels.
const TAG_GAP_PX = 4; // matches sx gap: 0.5 → 4px
const PLUS_CHIP_RESERVE_PX = 44; // rough reservation for the "+N" chip

const TAG_TEXT_SX = {
  fontSize: 11,
  color: "text.secondary",
  whiteSpace: "nowrap",
};

const TagsCell = ({ tags }) => {
  const containerRef = useRef(null);
  const measureRef = useRef(null);
  const [visibleCount, setVisibleCount] = useState(tags?.length || 0);

  const allTags = useMemo(() => tags || [], [tags]);

  const recompute = useCallback(() => {
    if (!containerRef.current || !measureRef.current) return;
    const containerWidth = containerRef.current.clientWidth;
    const chips = Array.from(measureRef.current.children);
    if (!chips.length) {
      setVisibleCount(0);
      return;
    }

    // Try fitting progressively. Reserve space for the "+N" chip unless
    // every tag fits.
    let used = 0;
    let fit = 0;
    for (let i = 0; i < chips.length; i++) {
      const w = chips[i].getBoundingClientRect().width;
      const withGap = i === 0 ? w : w + TAG_GAP_PX;
      const wouldOverflow =
        used + withGap >
        (i === chips.length - 1
          ? containerWidth
          : containerWidth - PLUS_CHIP_RESERVE_PX);
      if (wouldOverflow) break;
      used += withGap;
      fit = i + 1;
    }
    // Always show at least one tag if the container has any room.
    if (fit === 0 && chips.length > 0) fit = 1;
    setVisibleCount(fit);
  }, []);

  useEffect(() => {
    recompute();
    const el = containerRef.current;
    if (!el || typeof ResizeObserver === "undefined") return undefined;
    const ro = new ResizeObserver(() => recompute());
    ro.observe(el);
    return () => ro.disconnect();
  }, [recompute, allTags]);

  if (!allTags.length) return null;

  const visible = allTags.slice(0, visibleCount);
  const hidden = allTags.slice(visibleCount);

  return (
    <Box
      ref={containerRef}
      sx={{
        display: "flex",
        gap: 0.5,
        flexWrap: "nowrap",
        overflow: "hidden",
        width: "100%",
        alignItems: "center",
      }}
    >
      {/* Hidden measurement row — renders all tags off-screen so we can
          read their natural widths. */}
      <Box
        ref={measureRef}
        aria-hidden
        sx={{
          position: "absolute",
          visibility: "hidden",
          pointerEvents: "none",
          display: "flex",
          gap: 0.5,
          left: -9999,
          top: -9999,
        }}
      >
        {allTags.map((tag, i) => {
          const tagDef = TAG_LOOKUP[tag];
          return (
            <Typography
              key={`measure-${tag}`}
              component="span"
              sx={{ ...TAG_TEXT_SX, flexShrink: 0 }}
            >
              {i > 0 ? "· " : ""}
              {tagDef?.label || tag}
            </Typography>
          );
        })}
      </Box>

      {visible.map((tag, i) => {
        const tagDef = TAG_LOOKUP[tag];
        return (
          <Typography
            key={tag}
            component="span"
            sx={{ ...TAG_TEXT_SX, flexShrink: 0 }}
          >
            {i > 0 ? "· " : ""}
            {tagDef?.label || tag}
          </Typography>
        );
      })}

      {hidden.length > 0 && (
        <CustomTooltip
          show
          title={hidden.map((t) => TAG_LOOKUP[t]?.label || t).join(", ")}
          arrow
          size="small"
        >
          <Typography
            component="span"
            sx={{
              ...TAG_TEXT_SX,
              color: "text.tertiary",
              cursor: "default",
              flexShrink: 0,
            }}
          >
            {`· +${hidden.length}`}
          </Typography>
        </CustomTooltip>
      )}
    </Box>
  );
};

TagsCell.propTypes = {
  tags: PropTypes.arrayOf(PropTypes.string),
};

// ── Static filter fields ──
const OUTPUT_TYPE_LABELS = {
  pass_fail: "Pass/fail",
  percentage: "Percentage",
  deterministic: "Choices",
};

const STATIC_FILTER_FIELDS = [
  {
    value: "eval_type",
    label: "Eval Type",
    type: "enum",
    choices: ["agent", "llm", "code"],
  },
  {
    value: "output_type",
    label: "Output Type",
    type: "enum",
    choices: ["pass_fail", "percentage", "deterministic"],
    choiceLabels: OUTPUT_TYPE_LABELS,
  },
  {
    value: "template_type",
    label: "Type",
    type: "enum",
    choices: ["single", "composite"],
  },
  {
    value: "tags",
    label: "Tags",
    type: "enum",
    choices: EVAL_TAGS.map((t) => t.value),
    choiceLabels: Object.fromEntries(EVAL_TAGS.map((t) => [t.value, t.label])),
  },
];

// ── Helpers ──

function getInitials(name) {
  if (!name) return "?";
  const parts = name.trim().split(/\s+/);
  if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
  return name.slice(0, 2).toUpperCase();
}

const COLUMN_VISIBILITY_STORAGE_KEY = "evals-list-column-visibility";
const COLUMN_ORDER_STORAGE_KEY = "evals-list-column-order";

const EVAL_NAME_ACRONYMS = {
  ai: "AI",
  api: "API",
  bleu: "BLEU",
  codebleu: "CodeBLEU",
  csv: "CSV",
  faq: "FAQ",
  gleu: "GLEU",
  html: "HTML",
  http: "HTTP",
  id: "ID",
  json: "JSON",
  llm: "LLM",
  map: "MAP",
  mcc: "MCC",
  mrr: "MRR",
  ndcg: "NDCG",
  ner: "NER",
  nli: "NLI",
  pdf: "PDF",
  pii: "PII",
  qa: "QA",
  rag: "RAG",
  rouge: "ROUGE",
  sql: "SQL",
  url: "URL",
  wer: "WER",
  xml: "XML",
  yaml: "YAML",
};

export const formatEvalDisplayName = (name, displayName, owner) => {
  if (displayName && String(displayName).trim()) {
    return String(displayName).trim();
  }
  const raw = String(name || "");
  if (owner !== "system" || !raw.includes("_")) {
    return raw;
  }
  return raw
    .split("_")
    .filter(Boolean)
    .map((part) => {
      const low = part.toLowerCase();
      if (EVAL_NAME_ACRONYMS[low]) return EVAL_NAME_ACRONYMS[low];
      return part.charAt(0).toUpperCase() + part.slice(1).toLowerCase();
    })
    .join(" ");
};

const normalizeEvalListItem = (item) => {
  const templateType = item.template_type ?? item.templateType;
  const displayName = formatEvalDisplayName(
    item.name,
    item.display_name ?? item.displayName,
    item.owner,
  );
  const evalType = item.eval_type ?? item.evalType;
  const outputType = item.output_type ?? item.outputType;
  const createdByName = item.created_by_name ?? item.createdByName;
  const versionCount = item.version_count ?? item.versionCount;
  const currentVersion = item.current_version ?? item.currentVersion;
  const lastUpdated = item.last_updated ?? item.lastUpdated;
  const thirtyDayChart = item.thirty_day_chart ?? item.thirtyDayChart;
  const thirtyDayErrorRate =
    item.thirty_day_error_rate ?? item.thirtyDayErrorRate;
  const thirtyDayRunCount = item.thirty_day_run_count ?? item.thirtyDayRunCount;

  return {
    ...item,
    display_name: displayName,
    displayName,
    template_type: templateType,
    templateType,
    eval_type: evalType,
    evalType,
    output_type: outputType,
    outputType,
    created_by_name: createdByName,
    createdByName,
    version_count: versionCount,
    versionCount,
    current_version: currentVersion,
    currentVersion,
    last_updated: lastUpdated,
    lastUpdated,
    thirty_day_chart: thirtyDayChart,
    thirtyDayChart,
    thirty_day_error_rate: thirtyDayErrorRate,
    thirtyDayErrorRate,
    thirty_day_run_count: thirtyDayRunCount,
    thirtyDayRunCount,
  };
};

// Merge stored order with the canonical default — drop unknown ids, append
// any new fields that were added after the user persisted their order.
const mergeColumnOrder = (stored) => {
  if (!Array.isArray(stored) || stored.length === 0)
    return DEFAULT_COLUMN_ORDER;
  const valid = stored.filter((id) => DEFAULT_COLUMN_ORDER.includes(id));
  const missing = DEFAULT_COLUMN_ORDER.filter((id) => !valid.includes(id));
  return [...valid, ...missing];
};

// Sort field map — frontend column id → backend sort key. Created By sorts
// by the creator name the column shows (created_by_name).

const SORT_FIELD_MAP = {
  name: "name",
  lastUpdated: "updated_at",
  createdByName: "created_by_name",
};

// ── Component ──

const EvalsListView = () => {
  const navigate = useNavigate();
  const { role } = useAuthContext();
  const canEditEvals =
    RolePermission.EVALS[PERMISSIONS.EDIT_CREATE_DELETE_EVALS][role];

  // State
  const [searchQuery, setSearchQuery] = useState("");
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(25);
  const [sorting, setSorting] = useState([{ id: "lastUpdated", desc: true }]);
  const [selectedIds, setSelectedIds] = useState([]);
  const [filters, setFilters] = useState(null);
  const [filterAnchorEl, setFilterAnchorEl] = useState(null);
  const [displayAnchorEl, setDisplayAnchorEl] = useState(null);
  const [columnVisibility, setColumnVisibility] = useState(
    () => getStorage(COLUMN_VISIBILITY_STORAGE_KEY) || {},
  );
  const [columnOrder, setColumnOrder] = useState(() =>
    mergeColumnOrder(getStorage(COLUMN_ORDER_STORAGE_KEY)),
  );
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [deleteTargets, setDeleteTargets] = useState([]);
  const [addGroupOpen, setAddGroupOpen] = useState(false);

  const debouncedSearch = useDebounce(searchQuery.trim(), 500);

  // Derive API params
  const ownerFilter = filters?.owner_not
    ? filters.owner_not === "system"
      ? "user"
      : "all"
    : filters?.owner || "all";
  // `filters.name` from the dropdown is an exact-match list; a single typed
  // value falls back to `search` (fuzzy name__icontains). Multi-select is
  // sent as `filters.names` (name__in).
  const filterSearch = useMemo(() => {
    if (!filters) return null;
    if (filters.search) return filters.search;
    if (typeof filters.name === "string" && filters.name) return filters.name;
    return null;
  }, [filters]);
  const apiFilters = useMemo(() => {
    if (!filters) return null;
    const f = {};
    if (filters.eval_type) f.eval_type = filters.eval_type;
    if (filters.eval_type_not) f.eval_type_not = filters.eval_type_not;
    if (filters.output_type) f.output_type = filters.output_type;
    if (filters.output_type_not) f.output_type_not = filters.output_type_not;
    if (filters.template_type) f.template_type = filters.template_type;
    if (filters.template_type_not)
      f.template_type_not = filters.template_type_not;
    if (filters.tags) f.tags = filters.tags;
    if (filters.tags_not) f.tags_not = filters.tags_not;
    if (filters.created_by) f.created_by = filters.created_by;
    if (filters.created_by_not) f.created_by_not = filters.created_by_not;
    if (Array.isArray(filters.name) && filters.name.length > 0) {
      f.names = filters.name;
    } else if (Array.isArray(filters.names) && filters.names.length > 0) {
      f.names = filters.names;
    }
    if (Array.isArray(filters.name_not) && filters.name_not.length > 0) {
      f.names_not = filters.name_not;
    }
    return Object.keys(f).length > 0 ? f : null;
  }, [filters]);

  // Convert internal API-shaped state back to display-shaped state for
  // the filter panel. Collapses owner/created_by/owner_not/created_by_not
  // back to a single "owner" or "owner_not" field with user-visible values.
  const panelFilters = useMemo(() => {
    if (!filters) return null;
    const f = { ...filters };
    // Reconstruct negated owner display
    if (
      Array.isArray(filters.created_by_not) &&
      filters.created_by_not.length > 0
    ) {
      const negated = [...filters.created_by_not];
      if (filters.owner_not === "system") negated.push("System");
      f.owner_not = negated;
    } else if (filters.owner_not === "system") {
      f.owner_not = ["System"];
    }
    // Reconstruct positive owner display
    if (Array.isArray(filters.created_by) && filters.created_by.length > 0) {
      f.owner = [...filters.created_by];
    } else if (filters.owner === "system") {
      f.owner = ["System"];
    } else if (filters.owner === "user" || filters.owner === "all") {
      delete f.owner;
    }
    delete f.created_by;
    delete f.created_by_not;
    return f;
  }, [filters]);

  // Map TanStack sorting to API params
  const sortBy = sorting[0]
    ? SORT_FIELD_MAP[sorting[0].id] || "updated_at"
    : "updated_at";
  const sortOrder = sorting[0]?.desc ? "desc" : "asc";

  // Data fetching
  const { data, isLoading, isError, error, refetch } = useEvalsList({
    page,
    pageSize,
    search: debouncedSearch || filterSearch || null,
    ownerFilter,
    filters: apiFilters,
    sortBy,
    sortOrder,
  });

  const bulkDelete = useBulkDeleteEvals();

  const items = useMemo(
    () =>
      (Array.isArray(data?.items) ? data.items : []).map(normalizeEvalListItem),
    [data?.items],
  );
  const total = data?.total || 0;

  // Fetch all eval names for filter dropdowns
  const { data: allEvalNames } = useQuery({
    queryKey: ["evals", "all-names"],
    queryFn: async () => {
      const { data: resp } = await axios.post(
        endpoints.develop.eval.getEvalNames,
        {},
      );
      const raw = resp?.result ?? resp;
      return Array.isArray(raw) ? raw : [];
    },
    staleTime: 60 * 1000,
  });

  // Accumulate creators seen across renders so active filters don't shrink
  // the dropdown. Without this, filtering by one creator removes the others
  // from the list (since they're derived from the currently-loaded page).
  const creatorsRef = useRef(new Set());
  const [creatorsVersion, setCreatorsVersion] = useState(0);
  useEffect(() => {
    let changed = false;
    for (const item of items) {
      const c = item?.created_by_name;
      if (c && !creatorsRef.current.has(c)) {
        creatorsRef.current.add(c);
        changed = true;
      }
    }
    if (changed) setCreatorsVersion((v) => v + 1);
  }, [items]);

  const filterFields = useMemo(() => {
    const evalNames = (Array.isArray(allEvalNames) ? allEvalNames : [])
      .map((e) => e?.name)
      .filter(Boolean)
      .sort();
    const creators = [...creatorsRef.current].sort();
    return [
      { value: "name", label: "Name", type: "enum", choices: evalNames },
      { value: "owner", label: "Created By", type: "enum", choices: creators },
      ...STATIC_FILTER_FIELDS,
    ];
    // creatorsVersion is the reactivity bump — the real data is in the ref.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [allEvalNames, creatorsVersion]);

  // Fetch 30-day charts separately (ClickHouse, async)
  const templateIds = useMemo(() => items.map((item) => item.id), [items]);
  const {
    data: chartsRead,
    isLoading: chartsLoading,
    isFetching: chartsFetching,
    isError: chartsTransportError,
    refetch: refetchCharts,
  } = useEvalsListCharts(templateIds);
  const chartsData = useMemo(() => chartsRead?.charts || {}, [chartsRead]);
  const chartsAreExact =
    chartsRead?.query_complete === true &&
    chartsRead?.query_status === "complete" &&
    chartsRead?.query_sampled !== true &&
    chartsRead?.data_stale !== true;
  const chartsAreStale =
    chartsRead?.query_complete === false &&
    chartsRead?.query_status === "stale" &&
    chartsRead?.query_sampled !== true &&
    chartsRead?.data_stale === true;
  const chartsRenderable = chartsAreExact || chartsAreStale;
  const chartsUnavailable =
    !chartsLoading &&
    (chartsTransportError || (Boolean(chartsRead) && !chartsRenderable));

  // The controlled table contract uses these same stable record IDs.
  const rowSelection = useMemo(
    () => Object.fromEntries(selectedIds.map((id) => [id, true])),
    [selectedIds],
  );

  const handleRowSelectionChange = useCallback((_selection, selected) => {
    setSelectedIds(selected.map((item) => item.id));
  }, []);

  // Only visible, explicitly selected identities participate in bulk actions.
  const selectedItems = useMemo(
    () => items.filter((item) => selectedIds.includes(item.id)),
    [items, selectedIds],
  );

  // Column definitions — TanStack format
  const columns = useMemo(
    () => [
      {
        id: "name",
        accessorKey: "name",
        header: "Evaluation Name",
        meta: { flex: 1.5 },
        minSize: 200,
        cell: ({ getValue, row, tabIndex }) => {
          const name = getValue();
          return (
            <CustomTooltip
              size="small"
              type="black"
              show
              arrow
              title={
                row.original?.displayName && row.original.displayName !== name
                  ? `${row.original.displayName} (${name})`
                  : row.original?.displayName || name || ""
              }
              placement="top"
            >
              <Link
                component={RouterLink}
                to={`/dashboard/evaluations/${row.original.id}`}
                tabIndex={tabIndex}
                variant="s1"
                color="inherit"
                underline="hover"
                noWrap
                onClick={(event) => event.stopPropagation()}
                sx={{
                  "&:focus-visible": {
                    outline: (theme) =>
                      `2px solid ${theme.palette.border.focus}`,
                    outlineOffset: "-2px",
                  },
                }}
              >
                {row.original?.displayName || name}
              </Link>
            </CustomTooltip>
          );
        },
      },
      {
        id: "thirtyDayChart",
        accessorKey: "id",
        header: "30 day chart",
        size: 160,
        enableSorting: false,
        cell: ({ row }) => {
          const chartInfo = chartsData?.[row.original.id];
          if (chartsLoading || (chartsFetching && !chartsRead))
            return (
              <Box
                sx={{
                  py: 0.5,
                  width: "100%",
                  height: 32,
                  borderRadius: 1,
                  bgcolor: "action.hover",
                  animation: "pulse 1.5s ease-in-out infinite",
                  "@keyframes pulse": {
                    "0%,100%": { opacity: 0.4 },
                    "50%": { opacity: 0.7 },
                  },
                }}
              />
            );
          if (!chartsRenderable || !chartInfo) {
            return (
              <Typography variant="caption" color="text.disabled">
                Unavailable
              </Typography>
            );
          }
          return (
            <Box sx={{ width: "100%", overflow: "hidden" }}>
              <VolumeBarChart
                dailyVolume={chartInfo?.chart?.map((d) => d.value) || []}
                height={22}
              />
            </Box>
          );
        },
      },
      {
        id: "thirtyDayErrorRate",
        accessorKey: "id",
        header: "30 day error rate",
        size: 160,
        enableSorting: false,
        cell: ({ row }) => {
          const chartInfo = chartsData?.[row.original.id];
          if (chartsLoading || (chartsFetching && !chartsRead))
            return (
              <Box
                sx={{
                  py: 0.5,
                  width: "100%",
                  height: 32,
                  borderRadius: 1,
                  bgcolor: "action.hover",
                  animation: "pulse 1.5s ease-in-out infinite",
                  "@keyframes pulse": {
                    "0%,100%": { opacity: 0.4 },
                    "50%": { opacity: 0.7 },
                  },
                }}
              />
            );
          if (!chartsRenderable || !chartInfo) {
            return (
              <Typography variant="caption" color="text.disabled">
                Unavailable
              </Typography>
            );
          }
          return (
            <Box sx={{ width: "100%", overflow: "hidden" }}>
              <ErrorRateSparkline
                dailyValues={chartInfo?.error_rate?.map((d) => d.value) || []}
                height={22}
              />
            </Box>
          );
        },
      },
      {
        id: "evalType",
        accessorKey: "eval_type",
        header: "Eval Type",
        size: 100,
        enableSorting: false,
        cell: ({ getValue }) => <EvalTypeBadge type={getValue()} />,
      },
      {
        id: "tags",
        accessorKey: "tags",
        header: "Tags",
        size: 200,
        enableSorting: false,
        cell: ({ getValue }) => <TagsCell tags={getValue()} />,
      },
      {
        id: "createdByName",
        accessorKey: "created_by_name",
        header: "Created By",
        size: 150,
        enableSorting: true,
        cell: ({ getValue }) => {
          const name = getValue() || "Unknown";
          const isSystem = name === "System";
          return (
            <CustomTooltip show title={name} placement="top" arrow size="small">
              <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                <Avatar
                  sx={{
                    width: 24,
                    height: 24,
                    fontSize: "11px",
                    fontWeight: 600,
                  }}
                >
                  {isSystem ? (
                    <Iconify icon="solar:shield-check-bold" width={13} />
                  ) : (
                    getInitials(name)
                  )}
                </Avatar>
                <Typography variant="body2" noWrap sx={{ fontSize: "11px" }}>
                  {name}
                </Typography>
              </Box>
            </CustomTooltip>
          );
        },
      },
      {
        id: "lastUpdated",
        accessorKey: "last_updated",
        header: "Last updated",
        size: 120,
        cell: ({ getValue }) => {
          const val = getValue();
          if (!val) return null;
          try {
            return (
              <Typography variant="body2" noWrap sx={{ fontSize: "11px" }}>
                {formatDistanceToNow(new Date(val), { addSuffix: true })}
              </Typography>
            );
          } catch {
            return null;
          }
        },
      },
      {
        id: "currentVersion",
        accessorKey: "current_version",
        header: "Versions",
        size: 90,
        enableSorting: false,
        cell: ({ getValue, row }) => {
          const version = getValue();
          const isDraft = row.original.is_draft || version === "draft";
          if (isDraft || !version) return null;
          return (
            <Typography
              variant="body2"
              noWrap
              sx={{ fontSize: "11px", fontVariantNumeric: "tabular-nums" }}
            >
              {version}
            </Typography>
          );
        },
      },
      {
        id: "outputType",
        accessorKey: "output_type",
        header: "Output Type",
        size: 120,
        enableSorting: false,
        cell: ({ getValue }) => (
          <Typography variant="body2" noWrap sx={{ fontSize: "11px" }}>
            {OUTPUT_TYPE_LABELS[getValue()] || getValue()}
          </Typography>
        ),
      },
      {
        id: "templateType",
        accessorKey: "template_type",
        header: "Type",
        size: 110,
        enableSorting: false,
        cell: ({ getValue }) => (
          <Typography variant="body2" noWrap sx={{ fontSize: "11px" }}>
            {getValue() === "composite" ? "Composite" : "Single"}
          </Typography>
        ),
      },
    ],
    [chartsData, chartsFetching, chartsLoading, chartsRead, chartsRenderable],
  );

  // Apply user-defined order to the columns array. The `name` column is
  // locked and always rendered first; selection column (if any) stays too.
  const orderedColumns = useMemo(() => {
    const byId = new Map(columns.map((c) => [c.id, c]));
    const nameCol = byId.get("name");
    const ordered = columnOrder.map((id) => byId.get(id)).filter(Boolean);
    const seen = new Set(ordered.map((c) => c.id));
    if (nameCol) seen.add("name");
    const leftover = columns.filter((c) => !seen.has(c.id) && c.id !== "name");
    return [...(nameCol ? [nameCol] : []), ...ordered, ...leftover];
  }, [columns, columnOrder]);

  // Hidden columns — convert array to TanStack visibility map
  const hiddenColumns = useMemo(
    () => Object.keys(columnVisibility).filter((k) => !columnVisibility[k]),
    [columnVisibility],
  );

  const handleToggleColumn = useCallback((field) => {
    setColumnVisibility((prev) => {
      const next = {
        ...prev,
        [field]: prev[field] === false ? true : false,
      };
      setStorage(COLUMN_VISIBILITY_STORAGE_KEY, next);
      return next;
    });
  }, []);

  const handleResetColumns = useCallback(() => {
    removeStorage(COLUMN_VISIBILITY_STORAGE_KEY);
    removeStorage(COLUMN_ORDER_STORAGE_KEY);
    setColumnVisibility({});
    setColumnOrder(DEFAULT_COLUMN_ORDER);
  }, []);

  const handleReorderColumns = useCallback((nextOrder) => {
    setColumnOrder(nextOrder);
    setStorage(COLUMN_ORDER_STORAGE_KEY, nextOrder);
  }, []);

  const handleColumnVisibilityChange = useCallback((updater) => {
    setColumnVisibility((prev) => {
      const next = typeof updater === "function" ? updater(prev) : updater;
      setStorage(COLUMN_VISIBILITY_STORAGE_KEY, next);
      return next;
    });
  }, []);

  const activeFilterCount = useMemo(() => {
    if (!panelFilters) return 0;
    return Object.keys(panelFilters).filter(
      (k) => k !== "_tokens" && panelFilters[k],
    ).length;
  }, [panelFilters]);

  const handleCancelSelection = useCallback(() => {
    setSelectedIds([]);
  }, []);

  const handleDeleteConfirm = useCallback(async () => {
    // Preserve the existing refresh protection: require a new confirmation if
    // any target disappeared, rather than silently deleting a smaller set.
    if (
      deleteTargets.some(
        (target) => !items.some((item) => item.id === target.id),
      )
    ) {
      setDeleteDialogOpen(false);
      handleCancelSelection();
      return;
    }
    // System-owned evals cannot be deleted — filter them out and warn
    // the user if any were in the selection.
    const systemItems = deleteTargets.filter((item) => item.owner === "system");
    const deletable = deleteTargets.filter((item) => item.owner !== "system");

    if (systemItems.length > 0) {
      enqueueSnackbar(
        deletable.length > 0
          ? `${systemItems.length} system eval${
              systemItems.length > 1 ? "s" : ""
            } cannot be deleted and ${
              systemItems.length > 1 ? "were" : "was"
            } skipped.`
          : "System evals cannot be deleted.",
        { variant: "warning" },
      );
    }

    if (deletable.length === 0) {
      setDeleteDialogOpen(false);
      handleCancelSelection();
      return;
    }

    const ids = deletable.map((item) => item.id);
    await bulkDelete.mutateAsync(ids);
    setDeleteDialogOpen(false);
    handleCancelSelection();
  }, [deleteTargets, items, bulkDelete, handleCancelSelection]);
  return (
    <Box
      sx={{
        height: "100%",
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        overflow: "hidden",
        minHeight: 0,
      }}
    >
      {/* Top Controls */}
      <ListToolbar flexWrap="wrap" rowGap={1} sx={{ pt: 0, pb: 0 }}>
        <FormSearchField
          size="small"
          placeholder="Search"
          sx={{
            minWidth: "250px",
            "& .MuiOutlinedInput-root": { height: "30px" },
          }}
          searchQuery={searchQuery}
          onChange={(e) => {
            setSearchQuery(e.target.value);
            setPage(0);
          }}
        />
        <Button
          size="small"
          variant="outlined"
          startIcon={<Iconify icon="solar:filter-linear" width={14} />}
          endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
          onClick={(e) => setFilterAnchorEl(e.currentTarget)}
          sx={{
            borderColor: activeFilterCount > 0 ? "primary.main" : "divider",
            color: activeFilterCount > 0 ? "primary.main" : "text.secondary",
          }}
        >
          Filter{activeFilterCount > 0 ? ` (${activeFilterCount})` : ""}
        </Button>
        <Button
          size="small"
          variant="outlined"
          startIcon={<Iconify icon="solar:list-check-bold" width={14} />}
          onClick={(e) => setDisplayAnchorEl(e.currentTarget)}
          sx={{
            borderColor:
              hiddenColumns.length > 0 ? "primary.main" : "divider",
            color:
              hiddenColumns.length > 0 ? "primary.main" : "text.secondary",
          }}
        >
          Columns
        </Button>
        <Box sx={{ flex: 1 }} />
        {/* Right: bulk actions or create button */}
        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          {selectedItems.length > 0 ? (
            <>
              <Button
                variant="outlined"
                size="small"
                disabled={!canEditEvals}
                onClick={() => setAddGroupOpen(true)}
                startIcon={<Iconify icon="solar:add-linear" width={14} />}
              >
                Add group
              </Button>
              <BulkActionsBar
                selectedCount={selectedItems.length}
                onDelete={() => {
                  setDeleteTargets(selectedItems.map((item) => ({ ...item })));
                  setDeleteDialogOpen(true);
                }}
                onCancel={handleCancelSelection}
                canEditEvals={canEditEvals}
              />
            </>
          ) : (
            <>
              <Button
                variant="outlined"
                color="primary"
                size="small"
                startIcon={<Iconify icon="solar:add-linear" width={14} />}
                onClick={() => setAddGroupOpen(true)}
                disabled={!canEditEvals}
                sx={{ typography: "body2" }}
              >
                Add group
              </Button>
              <Button
                variant="contained"
                color="primary"
                startIcon={<Iconify icon="solar:add-linear" width={18} />}
                onClick={() => navigate("/dashboard/evaluations/create")}
                disabled={!canEditEvals}
                sx={{ typography: "body2" }}
              >
                Create evals
              </Button>
            </>
          )}
        </Box>
      </ListToolbar>

      {/* Catalog tier filter chips (Tiers 1–21) */}
      <TierFilterChips
        activeTags={/** @type {string[]} */ (filters?.tags || [])}
        onToggleTier={(tier) => {
          setFilters((prev) => {
            const safe = prev || {};
            const nextTags = toggleTierFilterTags(safe.tags || [], tier);
            if (!nextTags.length) {
              const next = { ...safe };
              delete next.tags;
              return Object.keys(next).length ? next : null;
            }
            return { ...safe, tags: nextTags };
          });
          setPage(0);
        }}
      />

      {/* Quick tag filters */}
      <Box
        sx={{
          display: "flex",
          gap: 0.5,
          flexWrap: "wrap",
          alignItems: "center",
        }}
      >
        {EVAL_TAGS.map((tag) => {
          const activeTagValues = /** @type {string[]} */ (filters?.tags || []);
          const tagValues = tag.match || [tag.value];
          const isActive = tagValues.some((v) => activeTagValues.includes(v));
          return (
            <Chip
              key={tag.value}
              icon={<Iconify icon={tag.icon} width={13} />}
              label={tag.label}
              size="small"
              variant={isActive ? "filled" : "outlined"}
              color="default"
              data-selected={isActive ? "true" : "false"}
              aria-pressed={isActive}
              onClick={() => {
                if (isActive) {
                  const toRemove = new Set(tagValues);
                  setFilters((prev) => {
                    const safe = prev || {};
                    const remaining = /** @type {string[]} */ (
                      safe.tags || []
                    ).filter((/** @type {string} */ v) => !toRemove.has(v));
                    if (!remaining.length) {
                      const next = { ...safe };
                      delete next.tags;
                      return Object.keys(next).length ? next : null;
                    }
                    return { ...safe, tags: remaining };
                  });
                } else {
                  setFilters((prev) => {
                    const safe = prev || {};
                    return {
                      ...safe,
                      tags: [
                        .../** @type {string[]} */ (safe.tags || []),
                        tag.value,
                      ],
                    };
                  });
                }
                setPage(0);
              }}
              sx={{
                cursor: "pointer",
                ...(isActive && {
                  color: "text.primary",
                  bgcolor: "action.selected",
                  borderColor: "text.secondary",
                }),
              }}
            />
          );
        })}
        {filters?.tags && (
          <Chip
            label="Clear"
            size="small"
            variant="outlined"
            onDelete={() => {
              setFilters((prev) => {
                const next = { ...prev };
                delete next.tags;
                return next;
              });
              setPage(0);
            }}
          />
        )}
      </Box>

      {chartsAreStale && (
        <Box
          role="status"
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 1,
            px: 1.25,
            py: 0.5,
            border: "1px solid",
            borderColor: "status.warning.border",
            borderRadius: 1,
          }}
        >
          <Typography variant="caption" color="text.secondary">
            Showing the last available 30-day chart data. The evaluation list is
            current.
          </Typography>
          <Button
            size="small"
            disabled={chartsFetching}
            onClick={() => refetchCharts()}
          >
            Retry charts
          </Button>
        </Box>
      )}

      {chartsUnavailable && (
        <Box
          role="alert"
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 1,
            px: 1.25,
            py: 0.5,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          <Typography variant="caption" color="text.secondary">
            The 30-day charts could not be loaded. The evaluation list is still
            available.
          </Typography>
          <Button
            size="small"
            disabled={chartsFetching}
            onClick={() => refetchCharts()}
          >
            Retry charts
          </Button>
        </Box>
      )}

      {/* A failed read is not an empty list. */}
      {isError && !items.length ? (
        <ListLoadError
          thing="evaluations"
          error={error}
          onRetry={() => refetch()}
        />
      ) : (
        <>
          {/* Table */}
          <DataTable
            columns={orderedColumns}
            data={items}
            isLoading={isLoading}
            rowCount={total}
            sorting={sorting}
            onSortingChange={setSorting}
            rowSelection={rowSelection}
            selectionScope={[
              page,
              pageSize,
              searchQuery,
              debouncedSearch,
              filters,
            ]}
            onRowSelectionChange={handleRowSelectionChange}
            columnVisibility={columnVisibility}
            onColumnVisibilityChange={handleColumnVisibilityChange}
            onRowClick={(row) => navigate(`/dashboard/evaluations/${row.id}`)}
            getRowId={(row) => row.id}
            enableSelection
            emptyMessage="No evaluations found"
          />

          {/* Pagination */}
          <DataTablePagination
            page={page}
            pageSize={pageSize}
            total={total}
            onPageChange={setPage}
            onPageSizeChange={(size) => {
              setPageSize(size);
              setPage(0);
            }}
          />
        </>
      )}

      {/* Filter panel */}
      <ObjectFilterPanel
        anchorEl={filterAnchorEl}
        open={Boolean(filterAnchorEl)}
        onClose={() => setFilterAnchorEl(null)}
        filterFields={filterFields}
        currentFilters={panelFilters}
        onApply={(result) => {
          // FilterPanel Basic tab returns {field: [values]}, Query tab returns [{field, op, value}]
          if (!result) {
            setFilters(null);
            setPage(0);
            return;
          }
          // Shared: split owner values into system scope + user names.
          // System with people keeps every owner and sends "System" as a
          // creator name: the server shows and filters system evals as
          // "System", so the list returns System rows and the people's rows.
          const normalizeOwner = (vals, isNeg, target) => {
            const hasSystem = vals.some((v) => v.toLowerCase() === "system");
            const userNames = vals.filter((v) => v.toLowerCase() !== "system");
            if (isNeg) {
              if (hasSystem) target.owner_not = "system";
              if (userNames.length) target.created_by_not = userNames;
            } else {
              if (hasSystem && !userNames.length) target.owner = "system";
              else if (!hasSystem && userNames.length) target.owner = "user";
              if (hasSystem && userNames.length) {
                target.created_by = ["System", ...userNames];
              } else if (userNames.length) {
                target.created_by = userNames;
              }
            }
          };
          if (Array.isArray(result)) {
            // Query tab — convert token array to flat object
            const flat = {};
            for (const t of result) {
              const val = Array.isArray(t.value)
                ? t.value
                : t.value
                  ? [t.value]
                  : [];
              if (!val.length) continue;
              const isNeg =
                t.operator === "is_not" || t.operator === "not_equals";
              if (t.field === "owner") {
                normalizeOwner(val, isNeg, flat);
              } else if (t.field === "name") {
                if (isNeg) {
                  flat.name_not = val;
                } else if (t.operator === "contains" && val.length === 1) {
                  flat.search = val[0];
                } else {
                  flat.name = val;
                }
              } else {
                const key = isNeg ? `${t.field}_not` : t.field;
                flat[key] = val;
              }
            }
            setFilters(Object.keys(flat).length > 0 ? flat : null);
          } else {
            // Basic tab — already a flat object {field: [values]}.
            const flat = { ...result };
            const isNegOwner = Boolean(flat.owner_not);
            const rawOwner = flat.owner_not || flat.owner;
            if (rawOwner) {
              const vals = Array.isArray(rawOwner) ? rawOwner : [rawOwner];
              delete flat.owner;
              delete flat.owner_not;
              normalizeOwner(vals, isNegOwner, flat);
            }
            setFilters(Object.keys(flat).length > 0 ? flat : null);
          }
          setPage(0);
        }}
        aiPlaceholder="e.g. 'show agent evals tagged Red Teaming'"
      />

      {/* Display options popover */}
      <DisplayOptionsPopover
        anchorEl={displayAnchorEl}
        open={Boolean(displayAnchorEl)}
        onClose={() => setDisplayAnchorEl(null)}
        hiddenColumns={hiddenColumns}
        onToggleColumn={handleToggleColumn}
        onReset={handleResetColumns}
        columnOrder={columnOrder}
        onReorderColumns={handleReorderColumns}
      />

      {/* Delete confirmation */}
      <BulkDeleteDialog
        open={deleteDialogOpen}
        count={deleteTargets.length}
        onConfirm={handleDeleteConfirm}
        onCancel={() => setDeleteDialogOpen(false)}
        isLoading={bulkDelete.isPending}
      />

      {/* Add-a-group drawer */}
      {addGroupOpen && (
        <AddGroupDrawer
          open={addGroupOpen}
          onClose={() => setAddGroupOpen(false)}
          initialMembers={selectedItems}
          navigateOnCreate
        />
      )}
    </Box>
  );
};

export default EvalsListView;
