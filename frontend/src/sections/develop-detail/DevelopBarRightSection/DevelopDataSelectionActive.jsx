import { styled } from "@mui/material/styles";
import {
  isDevelopEndpointOffered,
  resolveDevelopDatasetAccess,
} from "src/sections/develop-detail/DataTab/dataAccessGate";
import useDatasetAccess from "src/sections/common/Access/useDatasetAccess";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import {
  Box,
  Button,
  Divider,
  ListItemIcon,
  Menu,
  MenuItem,
  Typography,
  useMediaQuery,
} from "@mui/material";
import SelectionBar from "src/components/selection-bar";
import React, { useRef, useState } from "react";
import axios, { endpoints } from "src/utils/axios";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { enqueueSnackbar } from "src/components/snackbar";
import CreateEnvironmentTestDialog from "src/sections/simulate/environments/evidence/CreateEnvironmentTestDialog";
import { EVIDENCE_COPY } from "src/sections/simulate/environments/evidence/evidence.constants";
import CustomDialog from "../Common/CustomDialog/CustomDialog";
import DataMenuList from "../DataTab/DataMenuList/DataMenuList";
import DuplicateRowAction from "../DataTab/Duplicate/DuplicateRowAction";
import RunEvals from "../DataTab/RunEvals/RunEvals";
import "./developData.css";
import { useParams } from "react-router";
import SnackbarWithAction from "../Common/SnackbarWithAction";
import { trackEvent, Events, PropertyName } from "src/utils/Mixpanel";
import { useDevelopDetailContext } from "../Context/DevelopDetailContext";
import { useDevelopSelectedRowsStoreShallow } from "../states";
import PropTypes from "prop-types";
import { useGenerateRows } from "src/sections/common/AddData/GenerateRowsDialog";
import SyntheticMoreAction from "src/sections/common/AddData/SyntheticMoreAction";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import logger from "src/utils/logger";
import { DynamicColumnOriginTypes } from "../DataTab/common";
import {
  namesOf,
  readDatasetColumns,
  startAfterInputs,
  startPicked,
  startedMessage,
} from "../DataTab/RunEvals/runOnRows";
import { getCreatedRowsDatasetId } from "./createDatasetRowsResponse";
import CustomTooltip from "src/components/tooltip";
import AddToQueueDialog from "src/sections/annotations/queues/components/add-to-queue-dialog";
import AssignSplitsMenu from "../DataTab/Splits/AssignSplitsMenu";
import {
  useChangeSet,
  useChangeSetStore,
} from "../DataTab/Versions/changeSetStore";
import ArchiveRowsDialog from "../DataTab/Versions/ArchiveRowsDialog";
import TagRowsDialog from "../DataTab/Versions/TagRowsDialog";
import { DatasetExportDialog } from "src/sections/common/export/ExportDialog";
import { datasetSelectionFilter } from "src/sections/common/Selection/exportSelection";
import { usePendingChangesGate } from "../DataTab/Versions/PendingChangesGate";
import { writeExperimentRows } from "../DataTab/Versions/experimentRowsUrl";
import { rowIdsAfterGate } from "../DataTab/Versions/unsavedSelection";
import { useRunExperimentStoreShallow } from "../states";
import { selectionLabel } from "../DataTab/DataGrid/dataGridView";
import { KeyCap } from "src/sections/common/ux/KeyCap";
import {
  BULK_ROW_CAP,
  SelectionUnresolved,
  deleteSelectedRows,
  resolveSelectedRows,
  selectedCount as countSelected,
  selectionProblem,
  takeSelection,
} from "../DataTab/DataGrid/selectionRows";
import { describeShownRows, gridSort } from "../DataTab/DataGrid/shownRows";
import { nextPageOf } from "../DataTab/DataGrid/selectionRows";
import {
  parseVersionParam,
  useAsOfVersion,
} from "src/api/develop/dataset-versions";
import { useSearchParams } from "react-router-dom";
import {
  tableRequestFor,
  useAsOfView,
  useAsOfViewStore,
} from "../DataTab/Versions/versionedSource";
import { isPendingRowId } from "../DataTab/Versions/pendingRows";
import { restorableRows } from "../DataTab/Versions/versionText";
import {
  duplicateOps,
  duplicateToast,
  mergeToast,
  newDatasetToast,
} from "../DataTab/Versions/selectionCopies";
import { revealNewRows } from "../DataTab/DataGrid/newRowsReveal";
import { notify } from "src/sections/common/ux/toast";
import { useRestoreRowsDialog } from "../DataTab/Versions/RestoreRowsDialog";
import { useRegisterCommands } from "src/sections/common/CommandPalette/commandRegistry";
import DeleteRowAction from "../DataTab/Delete/DeleteRowAction";
import { datasetCaps } from "src/sections/develop/realBackendCaps";
import {
  DELETE_NEEDS_NO_PENDING,
  datasetRowsNow,
  deleteTooBigToStage,
  duplicateRowsClassic,
  isConflict,
  refusalSentence,
  rowsWord,
} from "../DataTab/Versions/classicWrites";

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const showSnackbar = (...args) =>
  typeof enqueueSnackbar === "function" ? enqueueSnackbar(...args) : undefined;

const StyledBox = styled(Box)(({ theme }) => ({
  gap: "12px",
  display: "flex",
  alignItems: "center",
  paddingX: "16px",
  borderRadius: theme.shape.borderRadius,
}));

const StyledTypography = styled(Typography)(({ theme }) => ({
  color: theme.palette.text.primary,
  fontWeight: theme.typography["fontWeightMedium"], // "500",
  ...theme.typography["s1"],
}));

const StyledButton = styled(Button)(({ theme }) => ({
  color: theme.palette.text.secondary,
  fontWeight: theme.typography["fontWeightRegular"], // "500",
  ...theme.typography["s1"],
  "&:hover": {
    backgroundColor: theme.palette.action.hover,
  },
}));

const LatestSelectionBar = () => {
  const { dataset } = useParams();
  const gridRef = useRef(null);
  const [isData, setIsData] = useState(false);
  const [isDuplicate, setIsDuplicate] = useState(false);
  const [isRunEval, setIsRunEval] = useState(false);
  // The rows handed to the environment test dialog: {ids, all} or null.
  const [evidence, setEvidence] = useState(null);
  const [noOfCopies, setNoOfCopies] = useState(0);
  const [anchorEl, setAnchorEl] = React.useState(null);
  const [anchorElSubmenu, setAnchorElSubmenu] = React.useState(null);
  const [targetDatasetId, setTargetDatasetId] = useState("");
  const [name, setName] = useState("");
  const { refreshGrid } = useDevelopDetailContext();
  const { selectAll, toggledNodes, resetSelectedRows } =
    useDevelopSelectedRowsStoreShallow((s) => ({
      selectAll: s.selectAll,
      toggledNodes: s.toggledNodes,
      resetSelectedRows: s.resetSelectedRows,
    }));

  const { role } = useAuthContext();

  const { gridApi } = useDevelopDetailContext();

  const navigate = useNavigate();
  // §7 collapses everything after New experiment below 1,280 px of content;
  // with the 200 px nav that is a 1,700 px window here.
  const narrow = useMediaQuery("(max-width:1699px)");
  const { addOp, hasPending, deletedRowIds } = useChangeSet(dataset);
  const queryClient = useQueryClient();
  const gate = usePendingChangesGate();
  // L1 (the capability contract): on the real backend rows are deleted and copied
  // at once (delete_row, duplicate-rows); the actions that need versions,
  // splits or row status are not offered.
  const caps = datasetCaps();
  const classic = caps.gridWrites === "classic";
  // duplicate-rows has no pending mode on the real backend: it saves the
  // copies at once and answers their ids, so a versioned real grid copies the
  // classic way too (no pending change, no Undo). Deletes follow it.
  const writesNow = classic || caps.real;
  // The selection the open delete confirm names (takeSelection), or null.
  const [confirmDelete, setConfirmDelete] = useState(null);
  const { initiateCreateMode } = useRunExperimentStoreShallow((st) => ({
    initiateCreateMode: st.initiateCreateMode,
  }));
  // Rows behind the selection (resolved once per action; select-all re-reads
  // the filtered table, ≤ 500 rows).
  const [resolving, setResolving] = useState(false);
  const [splitMenu, setSplitMenu] = useState(null); // {anchorEl, rows}
  const [queueMenu, setQueueMenu] = useState(null); // {anchorEl, rowIds}
  const [moreAnchor, setMoreAnchor] = useState(null);
  // the interface contract: row status (Approve / Needs review / Archive… / Restore).
  const [statusAnchor, setStatusAnchor] = useState(null);
  const [archiveRows, setArchiveRows] = useState(null);
  const [tagRows, setTagRows] = useState(null);
  const [exportFilter, setExportFilter] = useState(null);

  // The selection does not fit the rows the grid shows: say so, read the grid
  // again and, when it shows other rows, let go of the selection.
  const readAgain = (error) => {
    if (!(error instanceof SelectionUnresolved)) return;
    if (error.changed) unCheckedHandler();
    refreshGrid();
  };
  const sayUnresolved = (error, fallback) => {
    showSnackbar(selectionProblem(error, fallback), { variant: "error" });
    readAgain(error);
  };

  const withRows = async (fn, { keepNew = false } = {}) => {
    setResolving(true);
    try {
      const rows = await resolveSelectedRows({
        datasetId: dataset,
        api: gridApi.current,
        selectAll,
        toggledNodes,
      });
      fn(rows.filter((r) => !r.pending || (keepNew && r.pending === "new")));
    } catch (error) {
      setSplitMenu(null);
      sayUnresolved(error, "Couldn't read the selected rows.");
    } finally {
      setResolving(false);
    }
  };

  const handleClose = () => {
    setAnchorEl(null);
    setAnchorElSubmenu(null);
  };

  // the interface contract: status changes are pending changes too (Save version keeps them).
  const STATUS_DONE = {
    approved: "approved",
    needs_review: "marked for review",
  };
  const setStatus = (status, { restore = false } = {}) =>
    withRows(
      (rows) => {
        if (!rows.length) return;
        addOp({
          op: "set_status",
          row_ids: rows.map((r) => r.row_id),
          status,
          ...(restore ? { restore: true } : {}),
        });
        showSnackbar(
          `${rows.length} row${rows.length === 1 ? "" : "s"} ${restore ? "restored" : STATUS_DONE[status]} · saved with the next version`,
          { variant: "info" },
        );
        unCheckedHandler();
      },
      { keepNew: true },
    );
  const archive = (reason) => {
    const rows = archiveRows ?? [];
    setArchiveRows(null);
    if (!rows.length) return;
    addOp({
      op: "set_status",
      row_ids: rows.map((r) => r.row_id),
      status: "archived",
      reason,
    });
    showSnackbar(
      `${rows.length} row${rows.length === 1 ? "" : "s"} archived · saved with the next version`,
      { variant: "info" },
    );
    unCheckedHandler();
  };

  // Off the real backend a delete is a pending change (restorable until the
  // version is saved).
  const deletePending = () =>
    withRows((rows) => {
      if (!rows.length) return;
      addOp({ op: "delete_rows", row_ids: rows.map((r) => r.row_id) });
      trackEvent(Events.deleteRowSuccessful, {
        [PropertyName.deleteRow]: { selectedRow: rows.map((r) => r.row_id) },
      });
      showSnackbar(
        `${rows.length} row${rows.length === 1 ? "" : "s"} marked for deletion · restore from the Row column until you save`,
        { variant: "info" },
      );
      unCheckedHandler();
    });

  // Row-copy actions send explicit ids, so a "select all" copies exactly the
  // rows in view.
  // An explicit selection is known synchronously; "select all" re-reads the
  // rows the grid shows, and rejects when it can't be tied to them.
  // `withIds(fn)` calls fn with the ids either way.
  const withIds = (fn) => {
    if (!selectAll)
      return fn(toggledNodes.filter((id) => !isPendingRowId(id)));
    return resolveSelectedRows({
      datasetId: dataset,
      api: gridApi.current,
      selectAll,
      toggledNodes,
    })
      .then((rows) => fn(rows.filter((r) => !r.pending).map((r) => r.row_id)))
      .catch((error) => {
        // Said here for every action; the caller only closes its dialog.
        if (error instanceof SelectionUnresolved) sayUnresolved(error);
        throw error;
      });
  };

  // L1: delete now (real backend). A confirm first: there is no restore. The
  // confirm holds the selection it named; exactly that one is deleted.
  const { mutate: onDeleteRowsNow, isPending: isDeletingNow } = useMutation({
    // Reported here, so the app's own error toast stays quiet.
    meta: { errorHandled: true },
    mutationFn: deleteSelectedRows,
    onSuccess: (deleted, taken) => {
      setConfirmDelete(null);
      trackEvent(Events.deleteRowSuccessful, {
        [PropertyName.deleteRow]: taken.selectAll
          ? { selectedAllExcept: taken.toggledNodes }
          : { selectedRow: taken.toggledNodes },
      });
      unCheckedHandler();
      // "Rows added after vN" lists the last saved version, which still has
      // the deleted rows: go back to the latest rows.
      if (taken.shown.view)
        useAsOfViewStore.getState().setView(dataset, { addedSince: null });
      refreshGrid();
      // A server that answers no number gets no number on the screen.
      showSnackbar(
        deleted == null
          ? "Rows deleted successfully"
          : `${rowsWord(deleted)} deleted`,
        { variant: "success" },
      );
    },
    onError: (e) => {
      setConfirmDelete(null);
      showSnackbar(refusalSentence(e, "Couldn't delete the rows."), {
        variant: "error",
      });
      // The page and the server count other rows: select again, on new ones.
      if (isConflict(e)) {
        unCheckedHandler();
        refreshGrid();
      }
      readAgain(e);
    },
  });
  // The selection as it stands, or null after saying why it can't be used.
  const takeOrSay = () => {
    try {
      return takeSelection({
        datasetId: dataset,
        api: gridApi.current,
        selectAll,
        toggledNodes,
      });
    } catch (error) {
      sayUnresolved(error, "Couldn't read the selected rows.");
      return null;
    }
  };
  const askToDelete = () => setConfirmDelete(takeOrSay());
  // The import takes "every row but these" too, but no filter: a narrowed
  // select-all hands over its rows. Rows no version has saved yet do not exist
  // on the server, so they are never handed over.
  const openEvidence = () => {
    const taken = takeOrSay();
    if (!taken) return;
    const savedOnly = (ids) => ids.filter((id) => !isPendingRowId(id));
    const openWith = (ids) => {
      if (ids.length) setEvidence({ ids, all: false });
      else
        showSnackbar("None of the selected rows is in the saved version.", {
          variant: "info",
        });
    };
    if (taken.selectAll && !taken.shown.plain) {
      withRows((rows) => openWith(savedOnly(rows.map((r) => r.row_id))));
      return;
    }
    const ids = savedOnly(taken.toggledNodes);
    // `tableRows` counts saved rows only: when each is left out, just unsaved
    // rows are selected.
    if (!taken.selectAll) openWith(ids);
    else if (ids.length >= taken.tableRows) openWith([]);
    else setEvidence({ ids, all: true });
  };

  // Save version refuses a delete when the dataset's text or row count is
  // above the snapshot limits, and the page knows only the row count. So the
  // real backend deletes at once, after the same confirm, as it copies.
  const onDelete = () => {
    if (classic) return askToDelete();
    const deletesNow =
      writesNow ||
      deleteTooBigToStage({
        // Deletes that already wait share the version's one list of rows.
        count: selectedCount + (deletedRowIds?.length ?? 0),
        datasetRows: datasetRowsNow(queryClient, dataset) ?? gridTotal,
      });
    if (!deletesNow) return deletePending();
    if (hasPending)
      return showSnackbar(DELETE_NEEDS_NO_PENDING, { variant: "info" });
    return askToDelete();
  };

  const { mutate: onDuplicateDatasetRows, isPending: isDuplicateLoading } =
    useMutation({
      mutationFn: () =>
        withIds((selectedIds) =>
          writesNow
            ? duplicateRowsClassic({
                datasetId: dataset,
                rowIds: selectedIds,
                copies: noOfCopies,
              })
            : axios.post(endpoints.develop.duplicateDatasetRows(dataset), {
                num_copies: Number(noOfCopies),
                row_ids: selectedIds,
                selected_all_rows: false,
                // v2.1 g8: the copies come back as operations for the page's
                // pending changes (Save version keeps them, Undo drops them).
                pending: true,
              }),
        ),
      onSuccess: (res) => {
        const selectedIds = toggledNodes;
        trackEvent(Events.duplicateRowSuccessful, {
          [PropertyName.duplicateRow]: {
            rowId: selectedIds[0],
            num_copies: Number(noOfCopies),
          },
        });
        if (writesNow) {
          // L1: dev wrote the copies already (no pending change, no Undo).
          const r = res?.data?.result ?? {};
          setIsDuplicate(false);
          setTimeout(unCheckedHandler, 100);
          refreshGrid();
          showSnackbar(
            `Added ${rowsWord(Number(r.total_new_rows) || 0)} (copies of ${rowsWord(Number(r.source_rows) || selectedIds.length)})`,
            { variant: "success" },
          );
          return;
        }

        setIsDuplicate(false);
        setTimeout(unCheckedHandler, 100);
        const result = res?.data?.result ?? {};
        const ops = duplicateOps(
          result.operations,
          `${Date.now().toString(36)}-`,
        );
        ops.forEach((op) => addOp(op));
        const tempIds = ops.map((o) => o.temp_id);
        revealNewRows(dataset, tempIds);
        refreshGrid();
        notify(duplicateToast(result), {
          key: "rows-duplicate",
          undo: {
            onUndo: () =>
              useChangeSetStore
                .getState()
                .addOp(dataset, { op: "delete_rows", row_ids: tempIds }),
          },
        });
      },
      // the interface contract: a 400 (no selected row is in the latest version) says why.
      onError: (e) => {
        setIsDuplicate(false);
        if (e instanceof SelectionUnresolved) return;
        showSnackbar(
          typeof e?.result === "string"
            ? e.result
            : e?.message ?? "Couldn't duplicate the rows.",
          { variant: "error" },
        );
      },
    });

  const { mutate: onCreateDatasetRows, isPending: isCreateDatasetLoading } =
    useMutation({
      mutationFn: (newDatasetName) =>
        withIds((selectedIds) => {
          const resolvedName = newDatasetName || name;
          trackEvent(Events.addRowToNewDatasetSuccessful, {
            [PropertyName.rowToNewDataset]: {
              row_id: selectedIds[0],
              name: resolvedName,
            },
          });
          return axios.post(endpoints.develop.createDatasetRows(dataset), {
            row_ids: selectedIds,
            selected_all_rows: false,
            name: resolvedName,
          });
        }),
      onSuccess: ({ data }) => {
        const createdDatasetId = getCreatedRowsDatasetId(data);

        handleClose();
        setTimeout(unCheckedHandler, 100);
        refreshGrid();
        showSnackbar(
          <SnackbarWithAction
            message={newDatasetToast(selectedCount, name)}
            buttonText="View Dataset"
            onClick={() =>
              navigate(`/dashboard/develop/${createdDatasetId}?tab=data`)
            }
          />,
          {
            variant: "success",
          },
        );
      },
    });

  // What a run on the selected rows started, and what the server refused.
  const reportRun = ({ started, refused }, rowIds) => {
    // Also a 429: the limit on custom code opens no limit window.
    refused.forEach(({ items, error }) => {
      showSnackbar(
        `Couldn't run ${namesOf(items)}: ${refusalSentence(error, "try again.")}`,
        { variant: "error" },
      );
    });
    if (!started.length) return;
    const items = started.flatMap((s) => s.items);
    const ids = (...kinds) =>
      items.filter((i) => kinds.includes(i.originType)).map((i) => i.field);
    trackEvent(Events.rowEvaluationsRunSuccessful, {
      [PropertyName.rowEval]: {
        user_eval_metric_ids: ids("eval"),
        run_prompt_ids: ids("run_prompt"),
        dynamic_column_ids: ids(...DynamicColumnOriginTypes),
        row_ids: rowIds,
      },
    });
    refreshGrid();
    showSnackbar(startedMessage(started, rowIds.length), {
      variant: "success",
    });
  };

  const { mutate: onRunEvals, isPending: runEvalsLoading } = useMutation({
    // Reported here, so the app's own error toast stays quiet.
    meta: { errorHandled: true },
    mutationFn: () =>
      withIds(async (rowIds) => {
        const picked = gridRef.current?.api?.getSelectedRows() ?? [];
        return { ...(await startPicked(picked, rowIds)), rowIds };
      }),
    onSuccess: ({ started, refused, later, rowIds }) => {
      if (!rowIds.length) {
        showSnackbar("No saved rows are selected.", { variant: "info" });
        return;
      }
      reportRun({ started, refused }, rowIds);
      // Nothing started: the window stays open with the choice.
      if (!started.length) return;
      handleClose();
      setTimeout(unCheckedHandler, 100);
      if (!later.length) return;
      const inputs = new Set(later.flatMap((l) => l.inputs));
      showSnackbar(
        `${namesOf(later.map((l) => l.item))} will run after ${namesOf([...inputs])}. Keep this page open.`,
        { variant: "info" },
      );
      // Not returned: the run would count as pending until the last one starts.
      startAfterInputs({
        later,
        rowIds,
        readColumns: () => readDatasetColumns(dataset),
        onAnswer: (answer) => reportRun(answer, rowIds),
      }).catch((error) => logger.error("Waiting columns not run", error));
    },
    onError: (error) => {
      if (error instanceof SelectionUnresolved) return;
      showSnackbar(refusalSentence(error, "Couldn't read the selected rows."), {
        variant: "error",
      });
    },
  });

  const { mutate: onMergeRows, isPending: isMergeRowsLoading } = useMutation({
    mutationFn: (selectedTargetDatasetId) =>
      withIds((selectedIds) =>
        axios.post(endpoints.develop.mergeDatasetRows(dataset), {
          target_dataset_id: selectedTargetDatasetId || targetDatasetId,
          row_ids: selectedIds,
          selected_all_rows: false,
        }),
      ),
    onSuccess: (res, selectedTargetDatasetId) => {
      const resolvedTargetDatasetId =
        selectedTargetDatasetId || targetDatasetId;

      handleClose();
      setTimeout(unCheckedHandler, 100);
      refreshGrid();
      showSnackbar(
        <SnackbarWithAction
          message={mergeToast(res?.data?.result ?? {})}
          buttonText="View Dataset"
          onClick={() =>
            navigate(`/dashboard/develop/${resolvedTargetDatasetId}?tab=data`)
          }
        />,
        {
          variant: "success",
        },
      );
    },
    // v2.1 g8: a refusal (no column matches by name) says why.
    onError: (e) => {
      handleClose();
      if (e instanceof SelectionUnresolved) return;
      showSnackbar(
        typeof e?.result === "string"
          ? e.result
          : e?.message ?? "Couldn't add the rows to that dataset.",
        { variant: "error" },
      );
    },
  });

  const unCheckedHandler = () => {
    resetSelectedRows();
    gridApi.current?.setServerSideSelectionState?.({
      selectAll: false,
      toggledNodes: [],
    });
    gridApi.current?.deselectAll?.();
  };

  const context = gridApi.current?.getGridOption("context");
  const gridTotal = context?.filteredRowCount ?? context?.totalRowCount ?? 0;
  const selectedCount = countSelected({
    selectAll,
    toggledNodes,
    total: context?.totalRowCount,
  });
  // Re-render the count label when the version view changes.
  useAsOfView(dataset);
  const { filtered } = describeShownRows(dataset);
  const countLabel = selectionLabel({
    selectAll,
    count: selectedCount,
    total: gridTotal,
    filtered,
  });
  const overCap = selectedCount > BULK_ROW_CAP;
  const datasetAccess = resolveDevelopDatasetAccess(
    useDatasetAccess(dataset),
    Boolean(endpoints?.develop?.datasetAccess),
  );
  // While the access read is in flight or unavailable, keep legacy role gates
  // open so buttons don't flicker off; once loaded (or mocked in tests), enforce
  // the dataset's own permissions.
  const accessEnforced = Boolean(
    datasetAccess && !datasetAccess.isLoading && !datasetAccess.unavailable,
  );
  const canEditDataset = !accessEnforced || datasetAccess?.can?.edit !== false;
  const canRunDataset = !accessEnforced || datasetAccess?.can?.run !== false;
  const canDownloadDataset =
    !accessEnforced || datasetAccess?.can?.download !== false;
  const canUpdate =
    RolePermission.DATASETS[PERMISSIONS.UPDATE][role] && canEditDataset;
  const canRun =
    RolePermission.DATASETS[PERMISSIONS.UPDATE][role] && canRunDataset;
  const canDelete =
    RolePermission.DATASETS[PERMISSIONS.DELETE][role] && canEditDataset;

  // L5 G3: unsaved (new) rows go through the door too: `Save version &
  // continue` follows them into the saved version (the save's row_id_map),
  // so the wizard opens on exactly these rows; `Use vN without them` drops
  // the rows that version does not have.
  const startExperiment = () =>
    withRows(
      (rows) =>
        gate("experiment", (saved) => {
          // A temp id of a pending add_row is unsaved even when its grid
          // node was not loaded (the change set is the source of truth).
          const tempIds = new Set(
            (useChangeSetStore.getState().sets?.[dataset]?.ops ?? [])
              .filter((o) => o.op === "add_row")
              .map((o) => o.temp_id),
          );
          const ids = rowIdsAfterGate(
            rows.map((r) => ({
              id: r.row_id,
              unsaved: r.pending === "new" || tempIds.has(r.row_id),
            })),
            saved,
          );
          if (!ids.length) {
            showSnackbar(
              "None of the selected rows is in the saved version.",
              { variant: "info" },
            );
            return;
          }
          // v2.1 g8: `rows=` keeps the selection across a reload.
          writeExperimentRows(ids);
          initiateCreateMode({ prefill: { row_ids: ids } });
          showSnackbar(
            `New experiment on ${ids.length} selected row${ids.length === 1 ? "" : "s"}`,
            { variant: "info" },
          );
        }),
      { keepNew: true },
    );

  const runButton = (
    <StyledButton
      variant="text"
      size="small"
      disabled={!canRun}
      startIcon={
        <SvgColor
          src={`/assets/icons/action_buttons/ic_run_prompt.svg`}
          sx={{ width: "16px", height: "16px", color: "text.secondary" }}
        />
      }
      onClick={() => {
        trackEvent(Events.rowEvaluationsClicked);
        setIsRunEval(!isRunEval);
      }}
    >
      Run
    </StyledButton>
  );
  const duplicateButton = (
    <StyledButton
      variant="text"
      size="small"
      disabled={!canUpdate}
      startIcon={
        <Iconify icon="solar:copy-linear" sx={{ color: "text.secondary" }} />
      }
      onClick={() => {
        trackEvent(Events.duplicateRowClicked);
        setIsDuplicate(!isDuplicate);
      }}
    >
      Duplicate
    </StyledButton>
  );
  const deleteButton = (
    <StyledButton
      variant="text"
      size="small"
      disabled={!canDelete || resolving}
      startIcon={
        <SvgColor
          src={`/assets/icons/components/ic_delete.svg`}
          sx={{ width: "18px", height: "18px", color: "text.secondary" }}
        />
      }
      onClick={() => {
        trackEvent(Events.deleteRowClicked);
        onDelete();
      }}
    >
      Delete
    </StyledButton>
  );
  const environmentTestButton = (
    <StyledButton
      variant="text"
      size="small"
      disabled={!canUpdate || resolving}
      startIcon={
        <Iconify icon="solar:test-tube-linear" sx={{ color: "text.secondary" }} />
      }
      onClick={openEvidence}
    >
      {EVIDENCE_COPY.action}
    </StyledButton>
  );
  const addToDatasetMenu = (
    <Box>
      <DataMenuList
        handleClose={handleClose}
        setAnchorEl={setAnchorEl}
        anchorEl={anchorEl}
        setAnchorElSubmenu={setAnchorElSubmenu}
        anchorElSubmenu={anchorElSubmenu}
        setName={setName}
        loading={isCreateDatasetLoading || isMergeRowsLoading}
        onCreateDatasetRows={onCreateDatasetRows}
        onMergeRows={onMergeRows}
        setTargetDatasetId={setTargetDatasetId}
      />
    </Box>
  );

  return (
    <>
      <SelectionBar
        count={selectedCount}
        label={countLabel}
        onCancel={unCheckedHandler}
        actions={[
          {
            label: "Selected row actions",
            node: (
              <>
                {caps.selectionSplits && (
                  <StyledButton
                    variant="text"
                    size="small"
                    disabled={!canUpdate || resolving}
                    startIcon={
                      <Iconify
                        icon="solar:tag-linear"
                        sx={{ color: "text.secondary" }}
                      />
                    }
                    endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
                    onClick={(e) => {
                      const anchorEl = e.currentTarget;
                      setSplitMenu({ anchorEl, rows: null });
                      withRows((rows) => setSplitMenu({ anchorEl, rows }));
                    }}
                  >
                    Assign split
                  </StyledButton>
                )}
                <CustomTooltip
                  show={overCap}
                  title={`Select up to ${BULK_ROW_CAP} rows to add to a queue`}
                  placement="bottom"
                  size="small"
                  arrow
                >
                  <span>
                    <StyledButton
                      variant="text"
                      size="small"
                      disabled={!canUpdate || overCap || resolving}
                      startIcon={
                        <Iconify
                          icon="solar:list-plus-linear"
                          sx={{ color: "text.secondary" }}
                        />
                      }
                      onClick={(e) => {
                        const anchorEl = e.currentTarget;
                        withRows((rows) =>
                          setQueueMenu({
                            anchorEl,
                            rowIds: rows.map((r) => r.row_id),
                          }),
                        );
                      }}
                    >
                      Add to queue
                    </StyledButton>
                  </span>
                </CustomTooltip>
                {/* New experiment sends the create's row_ids; Generate, Download (n)
                    and Status & tags each have their own capability. */}
                {caps.selectionExperiment && (
                  <StyledButton
                    variant="text"
                    size="small"
                    disabled={!canRun || resolving}
                    startIcon={
                      <SvgColor
                        src="/assets/icons/action_buttons/ic_experiment.svg"
                        sx={{
                          width: 16,
                          height: 16,
                          color: "text.secondary",
                        }}
                      />
                    }
                    onClick={startExperiment}
                  >
                    New experiment
                  </StyledButton>
                )}
                {caps.selectionGenerate && (
                  <>
                    {/* the interface contract-8a: a model drafts rows like the selected ones (reviewed first). */}
                    <StyledButton
                      variant="text"
                      size="small"
                      disabled={!canUpdate || resolving}
                      startIcon={
                        <Iconify icon="solar:magic-stick-3-linear" width={14} />
                      }
                      onClick={() =>
                        withRows(
                          (rows) =>
                            rows.length &&
                            useGenerateRows.getState().open({
                              datasetId: dataset,
                              rowIds: rows.map((r) => r.row_id),
                            }),
                        )
                      }
                      data-testid="selection-generate"
                    >
                      {`Generate more like these (${selectedCount})`}
                    </StyledButton>
                  </>
                )}
                {caps.selectionDownload && (
                  <>
                    {/* HO D6 (the interface contract): the selected rows through Download… (every one). */}
                    <StyledButton
                      variant="text"
                      size="small"
                      disabled={!canDownloadDataset || resolving}
                      startIcon={
                        <Iconify icon="solar:download-linear" width={14} />
                      }
                      onClick={() =>
                        withRows(
                          (rows) =>
                            rows.length &&
                            setExportFilter(
                              datasetSelectionFilter(rows.map((r) => r.row_id)),
                            ),
                        )
                      }
                      data-testid="selection-download"
                    >
                      {`Download (${selectedCount})`}
                    </StyledButton>
                  </>
                )}
                {caps.selectionStatusTags && (
                  <>
                    <StyledButton
                      variant="text"
                      size="small"
                      disabled={!canUpdate || resolving}
                      startIcon={<Iconify icon="solar:checklist-linear" width={14} />}
                      endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
                      onClick={(e) => setStatusAnchor(e.currentTarget)}
                      data-testid="selection-status"
                    >
                      Status & tags
                    </StyledButton>
                    <Menu
                      anchorEl={statusAnchor}
                      open={Boolean(statusAnchor)}
                      onClose={() => setStatusAnchor(null)}
                    >
                      <MenuItem
                        onClick={() => {
                          setStatusAnchor(null);
                          setStatus("approved");
                        }}
                      >
                        <ListItemIcon>
                          <Iconify
                            icon="solar:checklist-linear"
                            width={14}
                          />
                        </ListItemIcon>
                        Approve
                      </MenuItem>
                      <MenuItem
                        onClick={() => {
                          setStatusAnchor(null);
                          setStatus("needs_review");
                        }}
                      >
                        <ListItemIcon>
                          <Iconify
                            icon="solar:history-linear"
                            width={14}
                          />
                        </ListItemIcon>
                        Mark as needs review
                      </MenuItem>
                      <MenuItem
                        onClick={() => {
                          setStatusAnchor(null);
                          withRows(
                            (rows) => rows.length && setArchiveRows(rows),
                          );
                        }}
                      >
                        <ListItemIcon>
                          <Iconify icon="solar:archive-linear" width={14} />
                        </ListItemIcon>
                        Archive…
                      </MenuItem>
                      <MenuItem
                        onClick={() => {
                          setStatusAnchor(null);
                          withRows((rows) => rows.length && setTagRows(rows), {
                            keepNew: true,
                          });
                        }}
                      >
                        <ListItemIcon>
                          <Iconify icon="solar:tag-linear" width={14} />
                        </ListItemIcon>
                        Tag…
                      </MenuItem>
                      <MenuItem
                        onClick={() => {
                          setStatusAnchor(null);
                          setStatus("approved", { restore: true });
                        }}
                      >
                        <ListItemIcon>
                          <Iconify
                            icon="solar:archive-up-bold"
                            width={14}
                          />
                        </ListItemIcon>
                        Restore
                      </MenuItem>
                    </Menu>
                    <TagRowsDialog
                      open={Boolean(tagRows)}
                      count={tagRows?.length ?? 0}
                      onClose={() => setTagRows(null)}
                      onApply={({ add, remove }) => {
                        const rows = tagRows ?? [];
                        setTagRows(null);
                        if (!rows.length) return;
                        addOp({
                          op: "set_tags",
                          row_ids: rows.map((r) => r.row_id),
                          add,
                          remove,
                        });
                        showSnackbar(
                          `${rows.length} row${rows.length === 1 ? "" : "s"} ${add.length ? `tagged ${add.join(", ")}` : `untagged ${remove.join(", ")}`} · saved with the next version`,
                          { variant: "info" },
                        );
                        unCheckedHandler();
                      }}
                    />
                    <ArchiveRowsDialog
                      open={Boolean(archiveRows)}
                      count={archiveRows?.length ?? 0}
                      onClose={() => setArchiveRows(null)}
                      onArchive={archive}
                    />
                  </>
                )}

                {/* shared-edit(F37): scoped generation from the resolved selection. */}
                <SyntheticMoreAction
                  datasetId={dataset}
                  count={selectedCount}
                  disabled={!canUpdate || resolving}
                  resolveRows={withRows}
                />
                {narrow ? (
                  <>
                    <StyledButton
                      variant="text"
                      size="small"
                      endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
                      onClick={(e) => setMoreAnchor(e.currentTarget)}
                    >
                      More
                    </StyledButton>
                    <Menu
                      anchorEl={moreAnchor}
                      open={Boolean(moreAnchor)}
                      onClose={() => setMoreAnchor(null)}
                    >
                      <MenuItem
                        disabled={!canRun}
                        onClick={() => {
                          setMoreAnchor(null);
                          trackEvent(Events.rowEvaluationsClicked);
                          setIsRunEval(true);
                        }}
                      >
                        <ListItemIcon>
                          <SvgColor
                            src="/assets/icons/action_buttons/ic_run_prompt.svg"
                            sx={{ width: 14, height: 14 }}
                          />
                        </ListItemIcon>
                        Run
                      </MenuItem>
                      <MenuItem
                        disabled={!canUpdate}
                        onClick={() => {
                          setMoreAnchor(null);
                          trackEvent(Events.duplicateRowClicked);
                          setIsDuplicate(true);
                        }}
                      >
                        <ListItemIcon>
                          <Iconify icon="solar:copy-linear" width={14} />
                        </ListItemIcon>
                        Duplicate
                      </MenuItem>
                      <MenuItem
                        disabled={!canUpdate || resolving}
                        onClick={() => {
                          setMoreAnchor(null);
                          openEvidence();
                        }}
                      >
                        <ListItemIcon>
                          <Iconify icon="solar:test-tube-linear" width={14} />
                        </ListItemIcon>
                        {EVIDENCE_COPY.action}
                      </MenuItem>
                      <MenuItem
                        disabled={!canDelete || resolving}
                        onClick={() => {
                          setMoreAnchor(null);
                          trackEvent(Events.deleteRowClicked);
                          onDelete();
                        }}
                      >
                        <ListItemIcon>
                          <SvgColor
                            src="/assets/icons/components/ic_delete.svg"
                            sx={{ width: 14, height: 14 }}
                          />
                        </ListItemIcon>
                        Delete
                      </MenuItem>
                    </Menu>
                    {addToDatasetMenu}
                  </>
                ) : (
                  <>
                    {runButton}
                    {duplicateButton}
                    {addToDatasetMenu}
                    {environmentTestButton}
                    {deleteButton}
                  </>
                )}
              </>
            ),
          },
        ]}
      />

      {evidence ? (
        <CreateEnvironmentTestDialog
          open
          onClose={() => setEvidence(null)}
          datasetId={dataset}
          sourceKind="dataset"
          ids={evidence.ids}
          selectedAllRows={evidence.all}
        />
      ) : null}

      <DatasetExportDialog
        open={Boolean(exportFilter)}
        onClose={() => setExportFilter(null)}
        datasetId={dataset}
        currentFilter={exportFilter}
      />
      <AssignSplitsMenu
        anchorEl={splitMenu?.anchorEl ?? null}
        onClose={() => setSplitMenu(null)}
        datasetId={dataset}
        loading={Boolean(splitMenu && !splitMenu.rows)}
        rowIds={(splitMenu?.rows ?? []).map((r) => r.row_id)}
        rowSplits={(splitMenu?.rows ?? []).map((r) => r.split_ids)}
      />
      {queueMenu && (
        <AddToQueueDialog
          anchorEl={queueMenu.anchorEl}
          onClose={() => setQueueMenu(null)}
          sourceType="dataset_row"
          sourceIds={queueMenu.rowIds}
          itemName="Row"
          onSuccess={() => setQueueMenu(null)}
        />
      )}

      {isRunEval && (
        <CustomDialog
          title="Run Evals & Prompts"
          actionButton="Run"
          open={isRunEval}
          className="dialogButton"
          loading={runEvalsLoading}
          isData={isData}
          onClose={() => {
            setIsData(false);
            setIsRunEval((prev) => !prev);
          }}
          onClickAction={() => onRunEvals()}
        >
          <RunEvals gridRef={gridRef} setIsData={setIsData} />
        </CustomDialog>
      )}

      {confirmDelete && (
        <CustomDialog
          title={`Delete Row${confirmDelete.count > 1 ? "s" : ""}`}
          color="error"
          actionButton="Delete"
          open
          preTitleIcon="solar:trash-bin-trash-bold"
          onClose={() => setConfirmDelete(null)}
          loading={isDeletingNow}
          onClickAction={() => onDeleteRowsNow(confirmDelete)}
        >
          <DeleteRowAction selectedCount={confirmDelete.count} />
        </CustomDialog>
      )}

      {isDuplicate && (
        <CustomDialog
          title="Duplicate Dataset Rows"
          actionButton="Duplicate"
          open={isDuplicate}
          className="dialogButton"
          onClose={() => setIsDuplicate((prev) => !prev)}
          loading={isDuplicateLoading}
          onClickAction={() =>
            gate("structural", () => onDuplicateDatasetRows())
          }
        >
          <DuplicateRowAction setNoOfCopies={setNoOfCopies} />
        </CustomDialog>
      )}
    </>
  );
};

/**
 * the interface contract (DV-06) · the selection bar as of an older version: read-only.
 * Only the count, `Download (n)` (the rows as they were in that version),
 * `Restore n deleted rows…` (when the selection holds rows deleted after
 * it, or by it under `compare=in`) and Clear. Every write is absent.
 */
const AsOfSelectionBar = ({ asOfNumber, versionId }) => {
  const { dataset } = useParams();
  const { gridApi } = useDevelopDetailContext();
  const view = useAsOfView(dataset);
  const { selectAll, toggledNodes, resetSelectedRows } =
    useDevelopSelectedRowsStoreShallow((s) => ({
      selectAll: s.selectAll,
      toggledNodes: s.toggledNodes,
      resetSelectedRows: s.resetSelectedRows,
    }));
  const [exportFilter, setExportFilter] = useState(null);
  // The sort too: the table can leave out rows that have no value to sort by.
  const { filters, search, sort } = describeShownRows(dataset, {
    sort: gridSort(gridApi.current),
  });
  // Select all: every row of the as-of table (N3, same narrowing), paged.
  const allRows = useQuery({
    queryKey: [
      "dataset-detail",
      dataset,
      "as-of-selection",
      versionId,
      view.compare,
      view.change,
      filters,
      search,
      sort,
    ],
    enabled: Boolean(selectAll && versionId),
    queryFn: async () => {
      const out = [];
      for (let page = 0; page !== null; ) {
        const req = tableRequestFor({
          datasetId: dataset,
          versionNumber: asOfNumber,
          versionId,
          compare: view.compare,
          change: view.change,
          params: {
            page_size: BULK_ROW_CAP,
            current_page_index: page,
            filters: JSON.stringify(filters),
            sort: JSON.stringify(sort),
            ...(search && {
              search: JSON.stringify({
                key: search,
                type: ["text", "image", "audio"],
              }),
            }),
          },
        });
        const { data } = await axios.get(req.url, { params: req.params });
        const rows = data?.result?.table ?? [];
        out.push(...rows);
        page = nextPageOf(data?.result?.metadata, page, rows.length);
      }
      return out;
    },
  });
  const rows = selectAll
    ? (allRows.data ?? []).filter((r) => !toggledNodes.includes(r.row_id))
    : toggledNodes.map(
        (id) => gridApi.current?.getRowNode?.(id)?.data ?? { row_id: id },
      );
  const restore = restorableRows(rows, asOfNumber);
  const { exportFrom, exportRows } = asOfExport(rows, asOfNumber);
  const context = gridApi.current?.getGridOption("context");
  const gridTotal = context?.filteredRowCount ?? context?.totalRowCount ?? 0;
  const count = selectAll
    ? allRows.data
      ? rows.length
      : Math.max(0, (context?.totalRowCount ?? 0) - toggledNodes.length)
    : toggledNodes.length;
  // Rows not in the viewed version are not counted unless the export reads
  // them from its parent (see asOfExport).
  const downloadCount = selectAll && !allRows.data ? count : exportRows.length;
  const countLabel = selectionLabel({
    selectAll,
    count,
    total: gridTotal,
    filtered: filters.length > 0 || Boolean(search),
  });
  const clear = () => {
    resetSelectedRows();
    gridApi.current?.deselectAll();
  };
  const openRestore = () =>
    restore && useRestoreRowsDialog.getState().open(restore);
  useRegisterCommands(
    "selection-as-of",
    restore
      ? [
          {
            id: "selection.restoreRows",
            label: "Restore selected rows…",
            icon: "solar:restart-linear",
            run: openRestore,
          },
        ]
      : [],
    [restore?.rows?.length, restore?.from],
  );
  const busy = Boolean(selectAll && allRows.isLoading);
  return (
    <StyledBox data-testid="selection-bar-as-of">
      <Box sx={{ display: "flex", alignItems: "center" }}>
        <StyledTypography sx={{ whiteSpace: "nowrap" }}>
          {countLabel}
        </StyledTypography>
      </Box>
      <Divider orientation="vertical" flexItem />
      {downloadCount > 0 ? (
        <StyledButton
          variant="text"
          size="small"
          disabled={busy || !exportRows.length}
          startIcon={<Iconify icon="solar:download-linear" width={14} />}
          onClick={() =>
            setExportFilter(
              datasetSelectionFilter(exportRows.map((r) => r.row_id)),
            )
          }
          data-testid="selection-download"
        >
          {`Download (${downloadCount})`}
        </StyledButton>
      ) : null}
      {restore ? (
        <StyledButton
          variant="text"
          size="small"
          startIcon={<Iconify icon="solar:restart-linear" width={14} />}
          onClick={openRestore}
          data-testid="selection-restore-rows"
        >
          {`Restore ${plural(restore.rows.length, "deleted row")}…`}
        </StyledButton>
      ) : null}
      <Divider orientation="vertical" flexItem />
      <StyledButton
        variant="text"
        size="small"
        onClick={clear}
        aria-label="Clear selection"
        sx={{
          padding: 0,
          minWidth: 0,
          marginRight: 2,
          color: "text.secondary",
          gap: 0.75,
        }}
      >
        Clear <KeyCap>Esc</KeyCap>
      </StyledButton>
      <DatasetExportDialog
        open={Boolean(exportFilter)}
        onClose={() => setExportFilter(null)}
        datasetId={dataset}
        currentFilter={exportFilter}
        versionNumber={exportFrom}
      />
    </StyledBox>
  );
};

/**
 * the interface contract review: what `Download (n)` exports as of vN. Rows this version
 * deleted (`change.kind = "deleted"`, compare=in) are not in vN: when the
 * selection holds only such rows they are exported as they were in its
 * parent (where the grid shows them from, and where Restore takes them
 * from); in a mixed selection only the rows in vN are exported.
 * @returns {{exportFrom: number, exportRows: object[]}}
 */
export function asOfExport(rows = [], asOfNumber) {
  const gone = (r) => r?.row_meta?.change?.kind === "deleted";
  const goneRows = rows.filter(gone);
  if (rows.length && goneRows.length === rows.length && asOfNumber > 1)
    return { exportFrom: asOfNumber - 1, exportRows: rows };
  return { exportFrom: asOfNumber, exportRows: rows.filter((r) => !gone(r)) };
}

AsOfSelectionBar.propTypes = {
  asOfNumber: PropTypes.number.isRequired,
  versionId: PropTypes.string,
};

/**
 * The floating selection bar of the Data grid: the full bar on the latest
 * version; as of an older version (`?version=N`, the interface contract) the read-only bar.
 */
const DevelopDataSelectionActive = () => {
  const { dataset } = useParams();
  const [searchParams] = useSearchParams();
  const asked = parseVersionParam(searchParams.get("version"));
  const asOfState = useAsOfVersion(
    dataset,
    ...(isDevelopEndpointOffered(endpoints?.develop?.versions?.list)
      ? []
      : [{ enabled: false }]),
  );
  // Until N1 answers, `?version=` counts as as-of (no write flashes in).
  const asOf = asked != null && (asOfState.isLoading || asOfState.isAsOf);
  if (asOf)
    return (
      <AsOfSelectionBar
        asOfNumber={asked}
        versionId={asOfState.isAsOf ? asOfState.version?.id : undefined}
      />
    );
  return <LatestSelectionBar />;
};

DevelopDataSelectionActive.propTypes = {};

export default DevelopDataSelectionActive;
