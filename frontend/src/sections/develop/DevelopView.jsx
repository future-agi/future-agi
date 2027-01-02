import {
  Box,
  Button,
  IconButton,
  InputAdornment,
  Menu,
  MenuItem,
  Skeleton,
  Stack,
  TextField,
  Typography,
  useMediaQuery,
} from "@mui/material";
import React, {
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useLocation, useNavigate } from "react-router";
import { handedDeleteOf } from "./deleteHandoff";
import { useQueryClient } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import ListToolbar from "src/components/list-toolbar";
import { DataTable, DataTablePagination } from "src/components/data-table";
import EmptyLayout from "src/components/EmptyLayout/EmptyLayout";
import { QUICKSTART_DATASET } from "src/components/empty-state/quickstarts";
import { useAuthContext } from "src/auth/hooks";
import { useBeforeUnload } from "src/hooks/useBeforeUnload";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import {
  trackEvent,
  Events,
  PropertyName,
  handleOnDocsClicked,
} from "src/utils/Mixpanel";
import axios, { endpoints } from "src/utils/axios";
import { useRunExperimentStore } from "src/sections/develop-detail/states";
import ConfigureDatasetModal from "src/sections/develop-detail/Common/ConfigureDatasetModal";
import DatasetSettingsDialog from "./organize/DatasetSettingsDialog";
import BaseColumnDrawer from "../develop-detail/BaseColumnsDrawer";
import useColumnLayout from "src/sections/common/ux/oneview/useColumnLayout";
import { ViewMenu } from "src/sections/common/ux/oneview/ViewMenu";
import { useViewUrlState } from "src/sections/common/ux/viewState";
import useShortcuts from "src/sections/common/ux/useShortcuts";
import KeyHintTooltip from "src/sections/common/ux/KeyHintTooltip";
import { KeyCap } from "src/sections/common/ux/KeyCap";
import EmptyState from "src/sections/common/ux/EmptyState";
import ErrorState from "src/sections/common/ux/ErrorState";
import ListLoadError from "src/sections/common/ux/ListLoadError";
import ConfirmDialog from "src/sections/common/ux/ConfirmDialog";
import { copyText } from "src/sections/common/ux/CopyButton";
import { notify } from "src/sections/common/ux/toast";
import { useRegisterCommands } from "src/sections/common/CommandPalette/commandRegistry";
import { openShortcutSheet } from "src/sections/common/ux/useShortcuts";
import { fmtCount } from "src/sections/common/format/fmt";
import { shortId } from "src/sections/common/ux/CopyId";
import { dsSize } from "src/theme/ds-tokens";
// GS-06 (options-truth L3 G10): the Add dataset drawer (manual rows, the
// Data tab's cell renderers, markdown) loads when it first opens.
const AddDatasetDrawer = React.lazy(
  () => import("./AddDatasetDrawer/AddDatasetDrawer"),
);
import DuplicateDataset from "./DuplicateDataset/DuplicateDataset";
import { DatasetExportDialog } from "src/sections/common/export/ExportDialog";
import { RowMenuList } from "./DatasetListCells";
import { isPrototypeMode } from "src/utils/prototype";
import { createDoorShown, offeredImportOptions } from "./importOptions";
import SelectionBar from "src/components/selection-bar";
import { datasetListColumns } from "./datasetListColumns";
import DatasetCardList from "./DatasetCardList";
import {
  DATASET_COLUMN_GROUPS,
  DATASET_LIST_SURFACE,
  datasetListCatalog,
  deleteConfirmCopy,
  LIST_URL_DEFAULTS,
  PAGE_SIZES,
  PHONE_QUERY,
  sortingFromParam,
  sortParamFrom,
} from "./datasetList";
// the interface contract (the interface contract §5, PRIMITIVES-the interface contract.md § Mount): the list query (filter,
// Group by, starred first), the folder rail, the star and the organise doors.
import {
  queryErrorSentence,
  useDatasetListQuery,
} from "./hooks/useDatasetListQuery";
import useDatasetStars from "./hooks/useDatasetStars";
import useDatasetStarSupport from "./hooks/useDatasetStarSupport";
import { useDatasetDeleteDependencies } from "./hooks/useDatasetDeleteDependencies";
import useGroupCollapse from "./hooks/useGroupCollapse";
import useDatasetOrganize from "./organize/useDatasetOrganize";
import useFolderActions from "./organize/useFolderActions";
import { useRealFolderInventory } from "./organize/realFolderApi";
import { folderPickAfterMutation } from "./organize/folderSelection";
import {
  DatasetFilterChips,
  DatasetListControls,
} from "./organize/DatasetListControls";
import FolderRail from "./organize/FolderRail";
import DatasetListSkeleton from "./DatasetListSkeleton";
import FolderBreadcrumb from "./organize/FolderBreadcrumb";
import { FolderDndProvider } from "./organize/FolderDnd";
import { railCounts, railPick, withRailPick } from "./organize/folderRailModel";
import { tableGroups } from "./organize/groupFilter";
import { datasetOrgColumns } from "./organize/orgColumns";
import {
  applySavedListState,
  filtersFromUrl,
  groupColumnOf,
  groupOfColumn,
  listFields,
  matchLine,
  queryableGroup,
  savedListState,
  urlFromFilters,
} from "./organize/datasetListView";
import { errorSentence, useDatasetStar } from "src/api/develop/dataset-org";
// L1 (the capability contract): what the real backend serves (get-datasets list,
// immediate writes); everything else on this page is hidden there.
import {
  cancelDatasetColumnsQueries,
  markDatasetsDeleting,
  unmarkDatasetsDeleting,
} from "./useDatasetColumnsLite";
import { REAL_ROW_ACTIONS, datasetCaps } from "./realBackendCaps";
import {
  cloneDatasetClassic,
  refusalSentence,
} from "src/sections/develop-detail/DataTab/Versions/classicWrites";

// IT-R4 G2 P6: the tab DatasetHeaderBar remembered for a dataset, or null.
const LAST_TABS = ["data", "experiments", "summary", "optimization"];
function lastTabOf(datasetId) {
  try {
    const t = window.localStorage.getItem(`dsx.lastTab.${datasetId}`);
    return LAST_TABS.includes(t) ? t : null;
  } catch {
    return null;
  }
}

const RESTORE_KEY = "fa.datasets.list.restore";
// The theme's md breakpoint (900 px) as a plain query, like PHONE_QUERY, so
// the page reads it with or without a theme in context.
const BELOW_MD_QUERY = "(max-width:899.95px)";
const UNDO_MS = 10000;
const DELETE_FAILED_MESSAGE =
  "Couldn't delete. The dataset is back in the list.";

const readJson = (store, key, fallback) => {
  try {
    const raw = window[store].getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch {
    return fallback;
  }
};
const writeJson = (store, key, value) => {
  try {
    window[store].setItem(key, JSON.stringify(value));
  } catch {
    // storage unavailable: this page only
  }
};

const DevelopView = () => {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { role } = useAuthContext();
  const caps = datasetCaps();
  const stars = useDatasetStarSupport();
  const huggingFaceCapability = useFeatureAllowed(
    CAPABILITY.HUGGING_FACE_IMPORT,
  );

  // URL = view state (DL#13): ?q=&sort=&page=&size= (replace).
  const [view, setView] = useViewUrlState({
    ...LIST_URL_DEFAULTS,
    starred: false,
  });
  const starredOnly =
    caps.real && caps.listStars && stars.available && view.starred;
  useEffect(() => {
    if (caps.real && view.starred && stars.unavailable)
      setView({ starred: false, page: 0 });
  }, [caps.real, view.starred, stars.unavailable, setView]);
  const [searchInput, setSearchInput] = useState(view.q);
  const searchRef = useRef(null);
  // The pending search write. Every door that leaves the list cancels it:
  // the list stays mounted (hidden) while the next page loads, so a late
  // write would replace the URL with the list again.
  const searchTimer = useRef(null);
  const cancelPendingSearch = useCallback(() => {
    clearTimeout(searchTimer.current);
    searchTimer.current = null;
  }, []);
  useEffect(() => {
    // Back / pasted link: the field follows the URL.
    setSearchInput((cur) => (cur.trim() === view.q ? cur : view.q));
  }, [view.q]);
  useEffect(() => {
    const t = setTimeout(() => {
      searchTimer.current = null;
      const q = searchInput.trim();
      if (q !== view.q) setView({ q, page: 0 });
    }, 250);
    searchTimer.current = t;
    return () => clearTimeout(t);
  }, [searchInput]); // eslint-disable-line react-hooks/exhaustive-deps

  const sorting = useMemo(() => sortingFromParam(view.sort), [view.sort]);
  const sortBy = sorting[0] ? sortParamFrom(sorting).split(":")[0] : null;
  const sortOrder = sorting[0]?.desc ? "desc" : "asc";

  // Selection by ID; query changes clear it, Back restores only present IDs.
  const restore = useRef(null);
  if (restore.current === null) {
    // One-shot: Back restores selection + scroll once, then forgets it.
    restore.current = readJson("sessionStorage", RESTORE_KEY, false);
    try {
      window.sessionStorage.removeItem(RESTORE_KEY);
    } catch {
      // storage unavailable
    }
  }
  const [selectedIds, setSelectedIds] = useState(
    () => restore.current?.selected ?? [],
  );
  const [activeId, setActiveId] = useState(null);
  const [pendingDelete, setPendingDelete] = useState([]); // hidden until undo window ends
  const [confirmItems, setConfirmItems] = useState(null);
  const deleteDeps = useDatasetDeleteDependencies(confirmItems, {
    enabled: Boolean(confirmItems?.length),
  });
  const [duplicateTarget, setDuplicateTarget] = useState(null);
  const [editTarget, setEditTarget] = useState(null);
  // the interface contract: the dataset `Download…` dialog.
  const [exportTarget, setExportTarget] = useState(null);
  const [compareOpen, setCompareOpen] = useState(false);
  const [contextMenu, setContextMenu] = useState(null); // {row, x, y}
  const [addOpen, setAddOpen] = useState(false);
  const [addStart, setAddStart] = useState(null); // {path, name}
  const tableBoxRef = useRef(null);
  // Under the md breakpoint (900 px): search on its own row, the secondary
  // actions in `More`, the folders above the list and the rows as cards.
  // Between 640 and 900 px the rail beside the table left the table too
  // narrow to read, so tablets and narrow windows take the phone layout.
  const phoneWidth = useMediaQuery(PHONE_QUERY);
  const belowMd = useMediaQuery(BELOW_MD_QUERY);
  const phone = phoneWidth || belowMd;
  const [moreAnchor, setMoreAnchor] = useState(null);

  // E724-3: when the real backend serves GET /model-hub/datasets/query/
  // (`caps.listQuery === "w9-query"`), structured filters (`f=`), Group by
  // (`group=`), and saved views apply live instead of being suppressed.
  const serverListQuery = !caps.real || caps.listQuery === "w9-query";
  const { filters, error: linkFilterError } = useMemo(() => {
    if (caps.listFilters && serverListQuery) return filtersFromUrl(view.f);
    if (caps.listFolders) {
      const parsed = filtersFromUrl(view.f);
      return {
        ...parsed,
        filters: parsed.filters.filter(
          (filter) =>
            filter.column_id === "folder" &&
            ["starts_with", "is_null"].includes(
              filter.filter_config?.filter_op,
            ),
        ),
      };
    }
    return { filters: [], error: null };
  }, [view.f, caps.listFilters, caps.listFolders, serverListQuery]);
  const setFilters = useCallback(
    (next) =>
      setView({
        f: urlFromFilters(next),
        ...(caps.real && next.some((c) => c?.column_id === "starred")
          ? { starred: false }
          : {}),
        page: 0,
      }),
    [setView, caps.real],
  );
  // The list never asks for a Group by the server would refuse.
  const queryGroup =
    caps.listGroupBy && serverListQuery ? queryableGroup(view.group) : "";
  const { data, isLoading, isError, error, refetch } = useDatasetListQuery({
    page: view.page,
    pageSize: view.size,
    search: view.q || null,
    sortBy,
    sortOrder,
    filters: view.f,
    groupBy: queryGroup,
    starred: starredOnly,
    folderPath:
      railPick(filters).kind === "folder"
        ? railPick(filters).path
        : railPick(filters).kind === "none"
          ? ""
          : undefined,
  });
  const folderInventory = useRealFolderInventory(caps.real && caps.listFolders);
  // The Filter and Group by menus list the values and metadata keys of every
  // dataset, so they are read when a menu first opens, not with each page.
  const [valuesWanted, setValuesWanted] = useState(false);
  const readValues = caps.real && serverListQuery && valuesWanted;
  const valuesQ = useDatasetListQuery(
    { pageSize: 1, includeFacets: true },
    { enabled: readValues },
  );
  const allValues = readValues ? valuesQ.data : null;
  const facets = allValues?.facets ?? data?.facets;
  const metadataTypes = allValues?.metadataTypes ?? data?.metadataTypes;
  // A refused query (a stale link's condition) keeps the page: the chips
  // stay so the condition can be removed, and the sentence says why.
  const refused = queryErrorSentence(error);
  // The rail counts the list without its own conditions (folder, Starred).
  const railRest = useMemo(
    () => withRailPick(filters, { kind: "all" }),
    [filters],
  );
  const railOwn = railRest.length !== filters.length;
  const railQ = useDatasetListQuery(
    { pageSize: 1, search: view.q || null, filters: urlFromFilters(railRest) },
    { enabled: railOwn && !(caps.real && caps.listFolders) },
  );
  const railData =
    caps.real && caps.listFolders
      ? {
          folders: folderInventory.data?.folders ?? [],
          total: folderInventory.data?.all_count ?? 0,
          facets: {
            starred: [
              { value: true, count: folderInventory.data?.starred_count ?? 0 },
            ],
          },
        }
      : railOwn
        ? railQ.data
        : data;
  // The footer's `2 of 9 datasets match`: the same search, no conditions.
  const allQ = useDatasetListQuery(
    { pageSize: 1, search: view.q || null },
    { enabled: filters.length > 0 && railRest.length > 0 },
  );
  const unfilteredTotal = railRest.length ? allQ.data?.total : railData?.total;
  const pick =
    caps.real && starredOnly ? { kind: "starred" } : railPick(filters);
  // The old per-browser pins become server stars, once.
  useDatasetStars({
    enabled: !caps.real && !isLoading && caps.listStars,
    onDone: () =>
      queryClient.invalidateQueries({ queryKey: ["datasets", "query"] }),
  });

  const fields = useMemo(
    () => listFields(facets, metadataTypes),
    [facets, metadataTypes],
  );
  // Group by rides the list query whenever server-backed querying is active.
  const groupBy = fields.some((f) => f.id === queryGroup) ? queryGroup : "";
  const grouped = Boolean(groupBy) && Array.isArray(data?.groups);
  const visibleGroups = useMemo(
    () =>
      grouped
        ? data.groups.map((g) => ({
            ...g,
            datasets: g.datasets.filter((d) => !pendingDelete.includes(d.id)),
          }))
        : null,
    [grouped, data, pendingDelete],
  );
  // Grouped, a dataset can sit in several groups: the rows are each once.
  const items = useMemo(() => {
    const source = visibleGroups
      ? visibleGroups.flatMap((g) => g.datasets)
      : (data?.items ?? []).filter((d) => !pendingDelete.includes(d.id));
    const seen = new Set();
    return source.filter((d) => !seen.has(d.id) && seen.add(d.id));
  }, [visibleGroups, data, pendingDelete]);
  const [collapsedGroups, toggleGroup] = useGroupCollapse(groupBy);

  // Columns like Excel (A1-01/02): default set fits 1280; the rest is one
  // click away behind `7 hidden`; remembered per user. the interface contract: + Folder,
  // Agents, Metadata and one per metadata key (all hidden by default).
  const metaKeys = Object.keys({
    ...(facets?.metadata ?? {}),
    ...(data?.facets?.metadata ?? {}),
    ...(data?.metadataTypes ?? {}),
    ...(metadataTypes ?? {}),
  }).join("\u0000");
  const metadataKeys = useMemo(
    () => (metaKeys ? metaKeys.split("\u0000") : []),
    [metaKeys],
  );
  const layout = useColumnLayout({
    surface: DATASET_LIST_SURFACE,
    columns: datasetListCatalog(metadataKeys),
  });
  const total = Math.max(0, (data?.total ?? 0) - pendingDelete.length);
  const byId = useMemo(
    () => Object.fromEntries(items.map((d) => [d.id, d])),
    [items],
  );
  const selectedItems = useMemo(
    () => selectedIds.map((id) => byId[id]).filter(Boolean),
    [selectedIds, byId],
  );

  // Restore list scroll after Back (DL#13).
  useEffect(() => {
    const top = restore.current?.scrollTop;
    if (!top || !items.length) return;
    const scroller = tableBoxRef.current?.querySelector(
      ".MuiDataGrid-virtualScroller",
    );
    if (scroller) scroller.scrollTop = top;
    restore.current = null;
  }, [items.length]);

  const canCreate = Boolean(RolePermission.DATASETS[PERMISSIONS.CREATE][role]);
  const canEdit = Boolean(RolePermission.DATASETS[PERMISSIONS.UPDATE][role]);
  const canDelete = Boolean(RolePermission.DATASETS[PERMISSIONS.DELETE][role]);

  const refreshGrid = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ["datasets", "list"] });
    queryClient.invalidateQueries({ queryKey: ["datasets", "query"] });
    queryClient.invalidateQueries({
      queryKey: ["develop", "dataset-name-list"],
    });
  }, [queryClient]);

  const openDataset = useCallback(
    (row, { newTab = false } = {}) => {
      // IT-R2 G2 P1: a dataset with experiments opens where its answer is
      // (the Experiments tab); one without any opens on its data.
      // IT-R4 G2 P6: …unless it was left on another tab (DatasetHeaderBar).
      // L1: on the real backend a dataset opens on its Data tab (the
      // Experiments tab is not part of the Datasets launch).
      const tab = caps.openOnExperimentsTab
        ? lastTabOf(row.id) ??
          (Number(row.numberOfExperiments) > 0 ? "experiments" : "data")
        : "data";
      const href = `/dashboard/develop/${row.id}?tab=${tab}`;
      if (newTab) {
        window.open(href, "_blank", "noopener");
        return;
      }
      const scroller = tableBoxRef.current?.querySelector(
        ".MuiDataGrid-virtualScroller",
      );
      writeJson("sessionStorage", RESTORE_KEY, {
        selected: selectedIds,
        scrollTop: scroller?.scrollTop ?? 0,
      });
      trackEvent(Events.datasetOpened, {
        [PropertyName.id]: row.id,
        [PropertyName.name]: row.name,
      });
      cancelPendingSearch();
      navigate(href, { state: { dataset: row } });
    },
    [navigate, selectedIds, caps.openOnExperimentsTab, cancelPendingSearch],
  );

  // L1: Duplicate on the real backend is dev's clone, sent as dev reads it
  // (no dry run: dev does not know it and would answer with a real copy),
  // so it copies at once and says where the copy is.
  const duplicateNow = useCallback(
    async (row) => {
      if (!row) return;
      try {
        const res = await cloneDatasetClassic(row.id);
        const r = res?.data?.result ?? {};
        refreshGrid();
        notify(`Duplicated "${row.name}" as "${r.dataset_name ?? "a copy"}"`, {
          variant: "success",
          key: "dataset-duplicate",
        });
      } catch (e) {
        notify(refusalSentence(e, `Couldn't duplicate "${row.name}".`), {
          variant: "error",
          key: "dataset-duplicate",
        });
      }
    },
    [refreshGrid],
  );
  const startDuplicate =
    caps.real && !caps.duplicateMove ? duplicateNow : setDuplicateTarget;

  const openAdd = useCallback((start = null) => {
    trackEvent(Events.addDatasetCLicked);
    setAddStart(start);
    setAddOpen(true);
  }, []);

  // The delete is sent when the Undo window ends, so the browser asks before
  // the tab closes with one still waiting.
  useBeforeUnload(pendingDelete.length > 0);
  // Delete: confirm by name with counts, hide at once, commit after the
  // Undo window (DL#45, F6).
  const commitDelete = useCallback(
    (rows) => {
      const ids = rows.map((r) => r.id);
      markDatasetsDeleting(ids);
      cancelDatasetColumnsQueries(queryClient, ids);
      setPendingDelete((p) => [...p, ...ids]);
      setSelectedIds((s) => s.filter((id) => !ids.includes(id)));
      const label =
        rows.length === 1
          ? `Deleted "${rows[0].name}"`
          : `Deleted ${fmtCount(rows.length, "dataset")}`;
      const toast = notify(label, {
        key: `dataset-delete:${ids.join(",")}`,
        undo: { onUndo: () => {}, ms: UNDO_MS },
      });
      toast.undone.then(async (undone) => {
        if (undone) {
          unmarkDatasetsDeleting(ids);
          setPendingDelete((p) => p.filter((id) => !ids.includes(id)));
          notify(
            rows.length === 1
              ? `Restored "${rows[0].name}"`
              : `Restored ${fmtCount(rows.length, "dataset")}`,
            { variant: "success", key: "dataset-restore" },
          );
          return;
        }
        try {
          await axios.delete(endpoints.develop.deleteDataset(), {
            data: { dataset_ids: ids },
          });
          cancelDatasetColumnsQueries(queryClient, ids);
          trackEvent(Events.datasetDeleteClicked);
        } catch {
          unmarkDatasetsDeleting(ids);
          notify(DELETE_FAILED_MESSAGE, {
            variant: "error",
            key: "dataset-delete-failed",
          });
        } finally {
          setPendingDelete((p) => p.filter((id) => !ids.includes(id)));
          refreshGrid();
        }
      });
    },
    [queryClient, refreshGrid],
  );

  // v2.1 g8 (header:more): the dataset page's Delete hands its dataset
  // here (router state), so it goes through the same hide + Undo window.
  const location = useLocation();
  const handedDelete = useMemo(
    () => handedDeleteOf(location.state),
    [location.state],
  );
  useEffect(() => {
    if (!handedDelete) return;
    navigate(`${location.pathname}${location.search}`, {
      replace: true,
      state: null,
    });
    commitDelete(handedDelete);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [handedDelete]);

  const { mutateAsync: setStar } = useDatasetStar();
  // The row menu's organise items reach the organise hook (declared below,
  // since it needs the selection) through this ref.
  const organizeRef = useRef(null);
  const allRowActions = useMemo(
    () => ({
      open: (row) => openDataset(row),
      openExperiments: (row) => {
        cancelPendingSearch();
        navigate(`/dashboard/develop/${row.id}?tab=experiments`);
      },
      newExperiment: (row) => {
        useRunExperimentStore.getState().initiateCreateMode({ prefill: {} });
        cancelPendingSearch();
        navigate(`/dashboard/develop/${row.id}?tab=data`);
      },
      // The row menu's own experiment doors (useExperimentListActions) call
      // this before they navigate.
      beforeNavigate: cancelPendingSearch,
      edit: (row) => setEditTarget(row),
      duplicate: (row) => startDuplicate(row),
      download: (row) => setExportTarget(row),
      copyLink: async (row) => {
        const ok = await copyText(
          `${window.location.origin}/dashboard/develop/${row.id}?tab=data`,
        );
        notify(ok ? `Link to "${row.name}" copied` : "Couldn't copy the link", {
          variant: ok ? "success" : "error",
          key: "copy-link",
        });
      },
      copyId: async (row) => {
        const ok = await copyText(row.id);
        notify(
          ok ? `Dataset id copied · ${shortId(row.id)}` : "Couldn't copy",
          {
            variant: ok ? "success" : "error",
            key: "copy-id",
          },
        );
      },
      remove: (row) => setConfirmItems([row]),
      // the interface contract transfer H1: Star / Unstar and the organise dialogs.
      star: async (row) => {
        try {
          await setStar({ id: row.id, on: !row.starred });
          notify(`${row.starred ? "Unstarred" : "Starred"} "${row.name}"`, {
            variant: "success",
            key: "dataset-star",
          });
        } catch (e) {
          notify(errorSentence(e), { variant: "error", key: "dataset-star" });
        }
      },
      organize: (kind, row) => organizeRef.current?.(kind, row),
    }),
    [navigate, openDataset, setStar, startDuplicate, cancelPendingSearch],
  );
  // L1: the real backend gets only the actions it serves (the row menu
  // shows nothing else). MAIN-RULING-EXPORT-CONTRACT keeps ordinary CSV's
  // callback in every build; the row menu still enforces download access.
  const rowActions = useMemo(
    () =>
      caps.real
        ? Object.fromEntries(
            [
              ...REAL_ROW_ACTIONS,
              "beforeNavigate",
              ...(caps.listStars && stars.available ? ["star"] : []),
              ...(caps.settings ? ["edit"] : []),
              ...(caps.listOrganize ? ["organize"] : []),
            ].map((key) => [key, allRowActions[key]]),
          )
        : allRowActions,
    [
      caps.real,
      caps.listStars,
      stars.available,
      caps.settings,
      caps.listOrganize,
      allRowActions,
    ],
  );

  // the interface contract, A6, A7: `Organize ▾`, ⌘K and the row menu open the same dialogs
  // on the selection (else the active row); folder actions plan over the
  // folder's whole subtree.
  const metadataCapability = useFeatureAllowed(CAPABILITY.DATASET_METADATA, {
    enabled: caps.real && caps.listMetadata,
  });
  const organize = useDatasetOrganize({
    metadataCapability,
    selected: selectedItems,
    active: byId[activeId] ?? null,
    canEdit,
    folders: railData?.folders ?? data?.folders ?? [],
  });
  // A row in the selection acts on the selection; any other row on itself.
  organizeRef.current = (kind, row) =>
    organize.openFor(kind, selectedIds.includes(row.id) ? undefined : [row]);
  const folderActions = useFolderActions(railData?.folders ?? [], (change) => {
    const current = railPick(filters);
    const next = folderPickAfterMutation(current, change);
    if (next !== current) setFilters(withRailPick(filters, next));
  });
  const hasFolders = Boolean(railData?.folders?.length);
  const railShown =
    caps.listFolders &&
    (hasFolders || (caps.real && folderInventory.isError));

  const columns = useMemo(
    () =>
      datasetListColumns({
        query: view.q,
        rowActions,
        canEdit,
        canDelete,
        draggable: canEdit && railShown && hasFolders,
        starsAvailable: stars.available,
        extra: serverListQuery ? datasetOrgColumns({ metadataKeys }) : [],
        real: caps.real,
      }),
    [
      view.q,
      rowActions,
      canEdit,
      canDelete,
      railShown,
      hasFolders,
      stars.available,
      serverListQuery,
      metadataKeys,
      caps.real,
    ],
  );

  // Keyboard (DL#19, DL#49): J/K move, Enter opens, X selects, N new, / search.
  const move = (step) => {
    if (!items.length) return;
    const i = items.findIndex((d) => d.id === activeId);
    const next =
      i < 0
        ? step > 0
          ? 0
          : items.length - 1
        : Math.max(0, Math.min(items.length - 1, i + step));
    setActiveId(items[next].id);
    // Grouped, a grid row's id is `<group>::<dataset id>`.
    const el = tableBoxRef.current?.querySelector(
      `[data-id="${items[next].id}"], [data-id$="::${items[next].id}"]`,
    );
    el?.scrollIntoView?.({ block: "nearest" });
  };
  const toggleSelect = (id) =>
    setSelectedIds((s) =>
      s.includes(id) ? s.filter((x) => x !== id) : [...s, id],
    );
  useShortcuts("list", {
    next: () => move(1),
    prev: () => move(-1),
    open: () => byId[activeId] && openDataset(byId[activeId]),
    select: () => activeId && toggleSelect(activeId),
    newDataset: () => canCreate && openAdd(),
    duplicate: () =>
      byId[activeId] && canEdit && startDuplicate(byId[activeId]),
    search: () => searchRef.current?.focus(),
  });
  useShortcuts(
    "global",
    { escape: () => setSelectedIds([]) },
    { enabled: selectedIds.length > 0, register: false },
  );

  useRegisterCommands(
    "datasets-list",
    [
      {
        id: "datasets.new",
        label: "New dataset",
        keywords: ["create", "add"],
        shortcut: "newDataset",
        icon: "solar:add-linear",
        run: () => openAdd(),
        when: () => canCreate,
      },
      {
        id: "datasets.upload",
        label: "Upload a file",
        keywords: ["csv", "json", "jsonl", "import"],
        icon: "solar:upload-linear",
        run: () => openAdd({ path: "uploadFile" }),
        when: () => canCreate,
      },
      {
        id: "datasets.fromTraces",
        label: "New dataset from production traces",
        keywords: ["observe", "sessions", "import"],
        icon: "solar:plug-circle-linear",
        run: () => openAdd({ path: "fromProduction" }),
        // Offered with the sheet it opens (productionImportCaps).
        when: () => canCreate && caps.listFromTracesCommand,
      },
    ],
    [canCreate, caps.listFromTracesCommand],
  );

  const rowSelection = useMemo(
    () => Object.fromEntries(selectedIds.map((id) => [id, true])),
    [selectedIds],
  );

  const searching = Boolean(view.q);
  const filtered = filters.length > 0;
  // One state for the whole list: while the first read is out or after it
  // failed there is no count to show, so the rail and the footer count stay
  // away (rows, empty and refused reads keep them). The read counts as out
  // until its first answer (or a refusal) lands, whatever the query reports
  // as loading, so a cold load shows the skeleton and not `0 datasets`.
  const answered = data != null || isError;
  const listFailed = isError && !refused;
  const listBusy = listFailed || ((isLoading || !answered) && !items.length);
  const noDatasetsAtAll =
    answered &&
    !isLoading &&
    !isError &&
    total === 0 &&
    !searching &&
    !filtered &&
    !starredOnly &&
    !pendingDelete.length;

  const newButton = (
    <KeyHintTooltip
      title={canCreate ? "New dataset" : "Viewers can't create datasets"}
      action="newDataset"
    >
      <span>
        <Button
          variant="contained"
          color="primary"
          disabled={!canCreate}
          size="small"
          startIcon={<Iconify icon="solar:add-linear" width={18} />}
          onClick={() => openAdd()}
          sx={{ typography: "body2" }}
        >
          New dataset
        </Button>
      </span>
    </KeyHintTooltip>
  );

  const [addEverOpened, setAddEverOpened] = useState(false);
  useEffect(() => {
    if (addOpen) setAddEverOpened(true);
  }, [addOpen]);
  const addDrawer = addEverOpened ? (
    <Suspense fallback={null}>
      <AddDatasetDrawer
        open={addOpen}
        startWith={addStart}
        onClose={() => {
          setAddOpen(false);
          setAddStart(null);
        }}
        refreshGrid={refreshGrid}
      />
    </Suspense>
  ) : null;

  // FR-DATASETS-B01: a workspace with no datasets opens on the first-run
  // screen, folders on or off. Folders that already exist keep the list (and
  // its rail) so they stay reachable; the list then shows the same first-run
  // state, and "No datasets on this page" is left for a workspace that has
  // datasets. The code quickstart creates its own dataset (create, columns,
  // rows, read back), so it runs on an empty workspace.
  const keepListForFolders =
    caps.listFolders && Boolean(railData?.folders?.length);
  const firstRunBody =
    createDoorShown("manuallyCreateDataset") &&
    createDoorShown("fromProduction")
      ? "A dataset holds the tasks you test your prompt or agent on. Upload a file, write rows by hand or import production traces."
      : offeredImportOptions(huggingFaceCapability).some(
            (option) =>
              option.id === "importFromHuggingface" && !option.disabled,
          )
        ? "A dataset holds the tasks you test your prompt or agent on. Upload a file, copy rows from another dataset or import one from Hugging Face."
        : "A dataset holds the tasks you test your prompt or agent on. Upload a file or start with a blank grid.";

  if (noDatasetsAtAll && !keepListForFolders) {
    return (
      <>
        <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
          <EmptyLayout
            title="Add your first dataset"
            description={firstRunBody}
            link="https://docs.futureagi.com/docs/dataset"
            linkText="Read the datasets guide"
            onLinkClick={() => handleOnDocsClicked("datasets_main_page")}
            action={newButton}
            icon="/assets/icons/navbar/hugeicons.svg"
            quickstart={QUICKSTART_DATASET}
          />
        </Box>
        {addDrawer}
      </>
    );
  }

  const showStarredInMore = caps.real && caps.listStars && !railShown;
  const showFolderInMore = caps.real && caps.listFolders;
  const moreItemsShown = showStarredInMore || showFolderInMore;
  // A refused read can come from the filter, or from anything else the URL
  // holds. Offer only what changes the next request, and always a way to ask
  // again, so no refusal leaves a button that does nothing.
  const filterSent = Boolean(view.f);
  const viewSet =
    filterSent || searching || starredOnly || Boolean(view.group || view.page);
  const sortSet = view.sort !== LIST_URL_DEFAULTS.sort;
  const resetListView = () => {
    cancelPendingSearch();
    setSearchInput("");
    setView({ ...LIST_URL_DEFAULTS, size: view.size, starred: false });
  };
  const emptyNode = refused ? (
    <EmptyState
      compact
      icon="solar:filter-outline"
      title={
        filterSent
          ? "This filter can't be answered"
          : "This view can't be answered"
      }
      body={refused}
      actions={[
        ...(filterSent
          ? [{ label: "Clear filters", onClick: () => setFilters([]) }]
          : []),
        ...(viewSet || sortSet
          ? [{ label: "Reset view", onClick: resetListView }]
          : []),
        { label: "Try again", onClick: () => refetch() },
      ]}
    />
  ) : starredOnly ? (
    <EmptyState
      compact
      icon="solar:star-linear"
      title="No starred datasets match"
      actions={[
        {
          label: "Show all datasets",
          onClick: () => setView({ starred: false, page: 0 }),
        },
      ]}
    />
  ) : filtered ? (
    <EmptyState
      compact
      icon="solar:filter-linear"
      title="No datasets match these filters"
      actions={[
        {
          label: "Clear filters",
          onClick: () => setFilters([]),
        },
      ]}
    />
  ) : searching ? (
    <EmptyState
      compact
      icon="solar:magnifer-linear"
      title={`No datasets match "${view.q}"`}
      body={
        caps.searchScope === "name"
          ? "Search looks at dataset names."
          : "Search looks at names, descriptions, tags and column names."
      }
      actions={[
        {
          label: "Clear search",
          onClick: () => setSearchInput(""),
        },
        ...(canCreate && createDoorShown("manuallyCreateDataset")
          ? [
              {
                label: `Create dataset named "${view.q}"`,
                icon: "solar:add-linear",
                onClick: () =>
                  openAdd({
                    path: "manuallyCreateDataset",
                    name: view.q,
                  }),
              },
            ]
          : []),
      ]}
    />
  ) : noDatasetsAtAll ? (
    <EmptyState
      compact
      title="Add your first dataset"
      body={firstRunBody}
      actions={
        canCreate
          ? [
              {
                label: "New dataset",
                icon: "solar:add-linear",
                onClick: () => openAdd(),
              },
            ]
          : []
      }
      docsHref="https://docs.futureagi.com/docs/dataset"
    />
  ) : (
    <EmptyState compact title="No datasets on this page" />
  );

  const confirm = confirmItems
    ? deleteConfirmCopy(confirmItems, {
        leaderboards: deleteDeps.leaderboards,
        results: deleteDeps.results,
        includeUnknownDownstreamWarning:
          !deleteDeps.loading && deleteDeps.isUnknown,
      })
    : null;
  // Grouped, each group shows its first datasets and `Show all n`: no pager.
  const showPager = !grouped && (total > view.size || view.page > 0);
  // The rail's counts come from the folder read on this backend; while it
  // is out the rows show without numbers rather than as 0.
  const counts =
    caps.real && caps.listFolders && folderInventory.data == null
      ? {}
      : railCounts(railData);
  const stripStarredFilter = (list) =>
    (list ?? []).filter((c) => c?.column_id !== "starred");
  const toggleStarredOnly = () => {
    const nextStarred = !starredOnly;
    setView({
      ...(nextStarred
        ? { f: urlFromFilters(stripStarredFilter(filters)) }
        : {}),
      starred: nextStarred,
      page: 0,
    });
  };
  const pickRail = (next) => {
    const base =
      next.kind === "starred" ? stripStarredFilter(filters) : filters;
    setView({
      f: urlFromFilters(
        withRailPick(
          base,
          caps.real && next.kind === "starred" ? { kind: "all" } : next,
        ),
      ),
      ...(caps.real ? { starred: next.kind === "starred" } : {}),
      page: 0,
    });
  };

  return (
    <>
    <Box
      sx={{
        position: "relative",
        height: "100%",
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        overflow: "hidden",
        minHeight: 0,
      }}
    >
      {/* Toolbar: fixed height, selection never shifts it (DL#16). One
          row of small controls at one height (dsSize.control.sm), so the
          search, the text buttons and New dataset share a baseline. */}
      <ListToolbar
        spacing={0}
        flexWrap="wrap"
        sx={{
          flexWrap: "wrap",
          gap: 1,
          minHeight: 40,
          pt: 0,
          pb: 0,
          flexShrink: 0,
        }}
      >
        <TextField
          inputRef={searchRef}
          size="small"
          value={searchInput}
          onChange={(e) => setSearchInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Escape") {
              e.stopPropagation();
              if (searchInput) setSearchInput("");
              else e.currentTarget.querySelector("input")?.blur();
            }
          }}
          placeholder={
            caps.searchScope === "name"
              ? "Search by name"
              : "Search name, tag or column"
          }
          inputProps={{ "aria-label": "Search datasets" }}
          disabled={listFailed}
          sx={{
            width: phone ? "100%" : 300,
            maxWidth: 1,
            // Faded like the Filter and Group buttons, with no grey fill.
            "& .MuiOutlinedInput-root.Mui-disabled": {
              "& .MuiOutlinedInput-notchedOutline": {
                borderColor: "divider",
              },
            },
            "& .MuiOutlinedInput-root": {
              height: dsSize.control.sm,
              minHeight: dsSize.control.sm,
              typography: "s2",
            },
            "& .MuiOutlinedInput-input": { py: 0 },
          }}
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <Iconify
                  icon="solar:magnifer-linear"
                  sx={{ color: "text.secondary" }}
                />
              </InputAdornment>
            ),
            endAdornment: (
              <InputAdornment position="end">
                {searchInput ? (
                  <IconButton
                    size="small"
                    aria-label="Clear search"
                    onClick={() => {
                      setSearchInput("");
                      searchRef.current?.focus();
                    }}
                  >
                    <Iconify icon="solar:close-linear" width={14} />
                  </IconButton>
                ) : (
                  <KeyCap>/</KeyCap>
                )}
              </InputAdornment>
            ),
          }}
        />
        {/* the interface contract, A3: Filter datasets and Group by (L1: not on the real
            backend, whose list takes no filter or grouping). Starred is
            one control: the rail's row while the folder rail shows, else
            this toggle (icon, label and a pressed look, like the one-view
            ActionBar's toggles). */}
        {caps.real && caps.listStars && !railShown && !phone && (
          <>
            <Button
              size="small"
              color="inherit"
              aria-pressed={starredOnly}
              aria-describedby={
                !stars.available ? "dataset-star-availability" : undefined
              }
              disabled={!stars.available}
              onClick={toggleStarredOnly}
              startIcon={
                <Iconify
                  icon={starredOnly ? "solar:star-bold" : "solar:star-linear"}
                  width={14}
                  sx={{ color: starredOnly ? "warning.main" : "inherit" }}
                />
              }
              sx={{
                typography: "s2",
                minWidth: 0,
                flexShrink: 0,
                whiteSpace: "nowrap",
                color: starredOnly ? "text.primary" : "text.secondary",
                bgcolor: starredOnly ? "action.selected" : "transparent",
              }}
            >
              Starred
            </Button>
            {!stars.available && (
              <Typography
                id="dataset-star-availability"
                role="status"
                typography="s3"
                color="text.secondary"
              >
                {stars.reason}
              </Typography>
            )}
          </>
        )}
        {/* The real list applies no filter or grouping: both controls stay
            on screen and list every entry, each turned off with its reason
            (the loaded rows name the metadata keys). */}
        {caps.listFilters && (
          <DatasetListControls
            filters={filters}
            onFilters={setFilters}
            group={groupBy}
            onGroup={(group) => setView({ group, page: 0 })}
            facets={facets}
            metadataTypes={metadataTypes}
            items={data?.items}
            available={serverListQuery}
            disabled={listFailed}
            onOpen={() => {
              setValuesWanted(true);
              if (valuesQ.isError) valuesQ.refetch();
            }}
            valuesLoading={readValues && valuesQ.isLoading}
            valuesError={
              readValues && valuesQ.isError
                ? "Couldn't load the values. Close this and open it again to retry."
                : null
            }
          />
        )}
        {/* IT-R5 G2 S4: one `View` (columns and the hidden count inside),
            not `Columns` plus a `7 hidden` chip. the interface contract: saved views of the
            list (search, sort, filter, Group by; never the page), shared
            with the workspace by editors. */}
        <ViewMenu
          surface={DATASET_LIST_SURFACE}
          columns={layout}
          groups={DATASET_COLUMN_GROUPS}
          sections={false}
          iconOnly={phone}
          disabled={listFailed}
          savedViews={
            caps.listSavedViews
              ? {
                  state: savedListState(view),
                  onApply: (state) =>
                    setView({ starred: false, ...applySavedListState(state) }),
                  canShare: canEdit,
                }
              : undefined
          }
          isModified={
            filtered || Boolean(groupBy) || starredOnly || searching || sortSet
          }
          onReset={() => {
            cancelPendingSearch();
            setSearchInput("");
            setView({
              f: "",
              group: "",
              q: "",
              sort: LIST_URL_DEFAULTS.sort,
              starred: false,
              page: 0,
            });
          }}
        />
        {pick.kind === "folder" && (
          <FolderBreadcrumb path={pick.path} onPick={pickRail} />
        )}
        <Box sx={{ flex: 1 }} />
        {phone && moreItemsShown && (
          <Button
            size="small"
            color="inherit"
            aria-haspopup="menu"
            aria-expanded={Boolean(moreAnchor)}
            onClick={(e) => setMoreAnchor(e.currentTarget)}
            startIcon={<Iconify icon="solar:menu-dots-linear" width={14} />}
            sx={{ flexShrink: 0, color: "text.secondary" }}
          >
            More
          </Button>
        )}
        {caps.real && caps.listFolders && !phone && (() => {
          const newFolderBtn = (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={!canEdit}
              startIcon={<Iconify icon="solar:add-folder-linear" width={14} />}
              onClick={() => folderActions.open("create", "")}
              sx={{
                flexShrink: 0,
                whiteSpace: "nowrap",
                color: "text.secondary",
                borderColor: "divider",
              }}
            >
              New folder
            </Button>
          );
          return canEdit ? (
            newFolderBtn
          ) : (
            <CustomTooltip
              show
              title="Viewers can't create folders"
              size="small"
            >
              <span>{newFolderBtn}</span>
            </CustomTooltip>
          );
        })()}
        {newButton}
      </ListToolbar>
      {phone && (
        <Menu
          open={Boolean(moreAnchor)}
          anchorEl={moreAnchor}
          onClose={() => setMoreAnchor(null)}
        >
          {showStarredInMore && (
            <MenuItem
              selected={starredOnly}
              disabled={!stars.available}
              onClick={() => {
                setMoreAnchor(null);
                toggleStarredOnly();
              }}
            >
              Starred
              {!stars.available && (
                <Typography
                  typography="s3"
                  color="text.secondary"
                  sx={{ ml: 1 }}
                >
                  {stars.reason}
                </Typography>
              )}
            </MenuItem>
          )}
          {showFolderInMore && (
            <MenuItem
              disabled={!canEdit}
              onClick={() => {
                setMoreAnchor(null);
                folderActions.open("create", "");
              }}
            >
              New folder
            </MenuItem>
          )}
        </Menu>
      )}

      {/* the interface contract: the conditions as chips, the left-out sentences, and why a
          condition was refused. */}
      {(filtered || refused || linkFilterError) && (
        <Box sx={{ flexShrink: 0 }}>
          <DatasetFilterChips
            filters={filters}
            onFilters={setFilters}
            facets={facets}
            metadataTypes={metadataTypes}
            leftOut={data?.leftOut}
          />
          {(refused || linkFilterError) && (
            <Typography
              role="alert"
              typography="s2"
              color="error.main"
              sx={{ mt: 0.5 }}
            >
              {refused ?? linkFilterError}
            </Typography>
          )}
        </Box>
      )}

      <FolderDndProvider selected={selectedItems} canEdit={canEdit}>
        <Box
          sx={{
            flex: !listBusy && !isError && !phone && items.length > 0 ? "0 1 auto" : 1,
            minHeight: 0,
            display: "flex",
            flexDirection: phone ? "column" : "row",
            gap: 1.5,
          }}
        >
          {/* the interface contract: the folder rail, while any dataset is in a folder. */}
          {railShown && !listBusy && (
            <Box
              sx={{
                width: phone ? "100%" : 208,
                flexShrink: 0,
                overflowY: "auto",
                ...(phone
                  ? { maxHeight: 160 }
                  : {
                      pr: 1.5,
                      borderRight: "1px solid",
                      borderColor: "divider",
                    }),
              }}
            >
              {caps.real && folderInventory.isError && (
                <ErrorState
                  thing="folders"
                  error={folderInventory.error}
                  onRetry={() => folderInventory.refetch()}
                />
              )}
              <FolderRail
                starsAvailable={stars.available}
                folders={railData.folders}
                {...counts}
                pick={pick}
                onPick={pickRail}
                onAction={folderActions.open}
                canEdit={canEdit}
              />
            </Box>
          )}
          <Box
            ref={tableBoxRef}
            sx={{
              flex: 1,
              minWidth: 0,
              minHeight: 0,
              display: "flex",
              flexDirection: "column",
            }}
          >
            {isError && !refused ? (
              <ListLoadError
                thing="datasets"
                error={error}
                onRetry={() => refetch()}
              />
            ) : listBusy ? (
              <DatasetListSkeleton
                phone={phone}
                bars={layout.visibleIds.length - 1}
                rail={railShown}
              />
            ) : phone ? (
              items.length ? (
                <DatasetCardList
                  items={items}
                  selectedIds={selectedIds}
                  onToggle={(id) =>
                    setSelectedIds((s) =>
                      s.includes(id) ? s.filter((x) => x !== id) : [...s, id],
                    )
                  }
                  onOpen={(row) => {
                    setActiveId(row.id);
                    openDataset(row);
                  }}
                  onContextMenu={(row, e) =>
                    setContextMenu({ row, x: e.clientX, y: e.clientY })
                  }
                  rowActions={rowActions}
                  canEdit={canEdit}
                  canDelete={canDelete}
                />
              ) : (
                emptyNode
              )
            ) : (
              <DataTable
                ariaLabel="Datasets"
                columns={columns}
                data={items}
                rowCount={total}
                sorting={sorting}
                onSortingChange={(next) =>
                  setView({ sort: sortParamFrom(next), page: 0 })
                }
                rowSelection={rowSelection}
                selectionScope={[
                  view.page,
                  view.size,
                  searchInput,
                  view.q,
                  view.f,
                  view.group,
                  starredOnly,
                ]}
                onRowSelectionChange={(_selection, selected) =>
                  setSelectedIds(selected.map((item) => item.id))
                }
                onRowClick={(row, event) => {
                  const newTab = Boolean(event?.metaKey || event?.ctrlKey);
                  if (!newTab) setActiveId(row.id);
                  openDataset(row, { newTab });
                }}
                onRowAuxClick={(row, event) => {
                  if (event?.button === 1) openDataset(row, { newTab: true });
                }}
                onRowContextMenu={(row, e) =>
                  setContextMenu({ row, x: e.clientX, y: e.clientY })
                }
                getRowClassName={(p) =>
                  p.row?.id === activeId ? "row-active" : ""
                }
                getRowId={(row) => row.id}
                layout={layout}
                headerMenu
                enableSelection
                selectOnHover
                fitContent
                showScrollbar
                pinnedRight="actions"
                rowHeight={dsSize.row.twoLine}
                // the interface contract: Group by as full-width group rows (`Show all n` on a
                // group larger than it shows); a column header's Group by is
                // the same setting.
                groups={tableGroups(visibleGroups, {
                  field: fields.find((f) => f.id === groupBy),
                  filters,
                  onShowAll: (nextFilters) =>
                    setView({
                      f: urlFromFilters(nextFilters),
                      group: "",
                      ...(caps.real &&
                      nextFilters.some((c) => c?.column_id === "starred")
                        ? { starred: false }
                        : {}),
                      page: 0,
                    }),
                })}
                collapsedGroups={collapsedGroups}
                onToggleGroup={toggleGroup}
                group={groupColumnOf(groupBy)}
                onGroup={(columnId) =>
                  setView({ group: groupOfColumn(columnId), page: 0 })
                }
                groupNoun="dataset"
                emptyContent={emptyNode}
              />
            )}
          </Box>
        </Box>
      </FolderDndProvider>

      {/* Footer: count + shortcut hint left, pager right (DL#43, DL#49). */}
      <Box
        data-toast-clear
        data-testid="datasets-list-footer"
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 2,
          minHeight: 40,
          // On a phone a divider with nothing under it (loading, error) is
          // just a stray line.
          borderTop: phone && listBusy ? "none" : "1px solid",
          borderColor: "divider",
          px: 1,
          flexShrink: 0,
        }}
      >
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="datasets-list-count"
          // A fixed slot, so the shortcuts hint stays where it is whether the
          // count shows yet or not.
          sx={{
            fontVariantNumeric: "tabular-nums",
            whiteSpace: "nowrap",
            minWidth: 96,
          }}
          aria-live="polite"
        >
          {listBusy
            ? ""
            : filtered && unfilteredTotal != null
              ? matchLine(total, unfilteredTotal, true)
              : searching
                ? `${fmtCount(total, "dataset")} match "${view.q}"`
                : fmtCount(total, "dataset")}
        </Typography>
        <Button
          size="small"
          color="inherit"
          onClick={() => openShortcutSheet({ surface: "list" })}
          sx={{
            typography: "s3",
            color: "text.secondary",
            gap: 0.5,
            ...(phone && { display: "none" }),
          }}
        >
          Press <KeyCap>?</KeyCap> for shortcuts
        </Button>
        <Box sx={{ flex: 1 }} />
        {showPager && (
          <DataTablePagination
            page={view.page}
            pageSize={view.size}
            total={total}
            pageSizeOptions={PAGE_SIZES}
            onPageChange={(p) => setView({ page: p })}
            onPageSizeChange={(size) => setView({ size, page: 0 })}
            sx={{ borderTop: "none", py: 0, px: 0, minHeight: 0 }}
          />
        )}
      </Box>

      {selectedItems.length > 0 && (
        <Box
          role="region"
          aria-label="Selection actions"
          sx={{
            position: "absolute",
            left: "50%",
            transform: "translateX(-50%)",
            bottom: 56,
            zIndex: 5,
            maxWidth: "calc(100% - 32px)",
          }}
        >
          <SelectionBar
            count={selectedItems.length}
            label={
              <Box component="span" aria-live="polite">
                {selectedItems.length} selected · <KeyCap>Esc</KeyCap>
              </Box>
            }
            onCancel={() => setSelectedIds([])}
            actions={[
              {
                label: "Duplicate",
                icon: "solar:copy-linear",
                onClick: () => startDuplicate(selectedItems[0]),
                disabled: !canCreate,
                hidden: selectedItems.length !== 1,
                tooltip: !canCreate
                  ? "Viewers can't duplicate datasets"
                  : undefined,
              },
              {
                label: "Compare datasets",
                icon: "solar:transfer-horizontal-linear",
                onClick: () => setCompareOpen(true),
                disabled: !canEdit,
                hidden: selectedItems.length < 2 || isPrototypeMode(),
                tooltip: canEdit
                  ? "Compare these datasets column by column"
                  : "Viewers can't compare datasets",
              },
              {
                label: "Organize",
                node: organize.menu,
                hidden: !caps.listOrganize,
              },
              {
                label: `Delete ${selectedItems.length}`,
                icon: "solar:trash-bin-trash-linear",
                onClick: () =>
                  setConfirmItems(selectedItems.map((item) => ({ ...item }))),
                disabled: !canDelete,
                tooltip: !canDelete
                  ? "Only owners and admins can delete datasets"
                  : undefined,
              },
            ]}
            sx={{
              height: "auto",
              minHeight: 32,
              flexWrap: "wrap",
              rowGap: 0.5,
            }}
          />
        </Box>
      )}
      {caps.listOrganize && organize.dialogs}
      {caps.listFolders && folderActions.dialog}

      {contextMenu && (
        <RowMenuList
          open
          row={contextMenu.row}
          actions={rowActions}
          canEdit={canEdit}
          canDelete={canDelete}
          onClose={() => setContextMenu(null)}
          anchorReference="anchorPosition"
          anchorPosition={{ top: contextMenu.y, left: contextMenu.x }}
        />
      )}

      {confirm && (
        <ConfirmDialog
          open
          title={confirm.title}
          body={confirm.body}
          items={confirmItems.length > 1 ? confirm.names : []}
          typedConfirm={confirm.typedConfirm}
          confirmLabel={confirm.confirmLabel}
          confirmDisabled={confirm.blocked}
          cancelLabel={confirm.blocked ? "Close" : undefined}
          onConfirm={() => {
            if (confirm.blocked) return;
            const rows = confirmItems;
            setConfirmItems(null);
            commitDelete(rows);
          }}
          onClose={() => setConfirmItems(null)}
        />
      )}

      <DatasetExportDialog
        open={Boolean(exportTarget)}
        onClose={() => setExportTarget(null)}
        datasetId={exportTarget?.id}
        datasetName={exportTarget?.name}
      />
      <DuplicateDataset
        open={Boolean(duplicateTarget)}
        onClose={() => {
          setDuplicateTarget(null);
          refreshGrid();
        }}
        refreshGrid={refreshGrid}
        selected={duplicateTarget}
      />
      {editTarget && caps.real && caps.settings && (
        <DatasetSettingsDialog
          datasetId={editTarget.id}
          onClose={() => setEditTarget(null)}
        />
      )}
      {editTarget && !caps.real && (
        <ConfigureDatasetModal
          open
          onClose={() => setEditTarget(null)}
          datasetId={editTarget.id}
          datasetName={editTarget.name}
          description={editTarget.description ?? ""}
          tags={editTarget.tags ?? []}
          title="Dataset settings"
          onSaved={refreshGrid}
        />
      )}
      {selectedItems.length > 1 && !isPrototypeMode() && (
        <BaseColumnDrawer
          baseColumnDrawerVisible={compareOpen}
          selectedDatasets={selectedItems.map((d) => d.id)}
          onBaseColumnDrawerClose={() => setCompareOpen(false)}
          selectedDatasetsValues={selectedItems.map((d) => d.name)}
          compareFromOutside={true}
        />
      )}
    </Box>
      {addDrawer}
    </>
  );
};

export default DevelopView;
