import React, { useCallback, useEffect, useMemo, useState } from "react";
import { endpoints } from "src/utils/axios";
import { isDevelopEndpointOffered } from "src/sections/develop-detail/DataTab/dataAccessGate";
import PropTypes from "prop-types";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  Skeleton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import { LoadingButton } from "@mui/lab";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { KeyHintTitle } from "src/sections/common/ux/KeyHintTooltip";
import usePhone from "src/sections/common/ux/usePhone";
import { KeyCap } from "src/sections/common/RowPanel/ShortcutSheet";
import { localiseCap } from "src/utils/keymap";
import TextDiff, {
  TextDiffLegend,
} from "src/sections/common/ValueViewer/TextDiff";
import { VersionNumber } from "src/sections/common/Datasets/VersionChip";
import {
  apiErrorMessage,
  latestOf,
  useDatasetVersions,
  useSaveDatasetVersion,
  useVersionRows,
} from "src/api/develop/dataset-versions";
import { useDataGridView } from "../DataGrid/useDataGridView";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { useAuthContext } from "src/auth/hooks";
import { useDevelopDetailContext } from "../../Context/DevelopDetailContext";
import { ROW_STATUS_LABEL } from "./changeSetStore";
import {
  createdColumnsText,
  useChangeSet,
  useCreatedColumnsStore,
} from "./changeSetStore";
import {
  ChangeItem,
  ChangeList,
  FooterNote,
  KindBadge,
  CellValueChange,
  ValueLine,
  SplitDelta,
  sectionLabelSx,
} from "./ChangeParts";
import { columnLabel, gridApiOf, rowLabelFor } from "./changeLabels";
import { BRAND_FOCUS_SX } from "./brandFocus";
import {
  allTags,
  describeChangeSet,
  groupOpsByRow,
  pendingCountsText,
  shortValue,
  tagError,
  tagMoveText,
} from "./versionText";

const cellText = (cell) => cell?.cell_value ?? cell?.cellValue ?? null;

// The dialog reports its own failures inline, so no toast covers it.
const SHOWN_INLINE = Object.freeze({ errorHandled: true });

// Keys of a refusal that name it for code, not for people.
const NOT_FOR_PEOPLE = new Set(["code", "error_code", "type", "status"]);

/** The inline sentence for a failed save, field messages included. */
const saveErrorText = (error) => {
  const result = error?.result;
  if (result && typeof result === "object") {
    if (typeof result.message === "string" && result.message.trim())
      return result.message;
    const fields =
      result.details && typeof result.details === "object"
        ? result.details
        : result;
    const parts = Object.entries(fields)
      .filter(([key]) => !NOT_FOR_PEOPLE.has(key))
      .flatMap(([, value]) => value)
      .filter((v) => typeof v === "string" && v.trim());
    if (parts.length) return parts.join(" ");
  }
  return apiErrorMessage(error, "Couldn't save the version.");
};

/**
 * Save version (PRODUCT-SPEC §3.5): the pending change-set grouped by row,
 * each change with Revert and a word diff, a description (the auto text is
 * saved when left empty) and an optional tag. ⌘↵ saves.
 */
const NO_COLS = [];

const SaveVersionDialog = ({ open, datasetId, onClose, onSaved }) => {
  const cs = useChangeSet(datasetId);
  // No keyboard on a touch screen: the shortcut keycap stays off it.
  const phone = usePhone();
  // integration (DV-01): columns added with these changes (not versioned).
  const createdCols = useCreatedColumnsStore(
    (st) => st.cols[datasetId] ?? NO_COLS,
  );
  const { user } = useAuthContext();
  const { gridApi: gridRef } = useDevelopDetailContext();
  const { data: versions = [], refetch: refetchVersions } =
    useDatasetVersions(datasetId, {
      enabled: isDevelopEndpointOffered(endpoints?.develop?.versions?.list),
    });
  const latest = latestOf(versions);
  const baseId = cs.baseVersionId ?? latest?.id ?? null;
  const base = versions.find((v) => v.id === baseId) ?? latest;
  const nextNumber = (latest?.number ?? 0) + 1;

  const [description, setDescription] = useState("");
  const [tag, setTag] = useState("");
  const [conflict, setConflict] = useState(false);
  const [error, setError] = useState(null);
  const [violations, setViolations] = useState(null);
  const [rebasedOn, setRebasedOn] = useState(null);
  const gridView = useDataGridView(datasetId);
  const save = useSaveDatasetVersion(datasetId, { meta: SHOWN_INLINE });

  useEffect(() => {
    if (!open) return;
    setDescription("");
    setTag("");
    setConflict(false);
    setError(null);
    setViolations(null);
    setRebasedOn(null);
  }, [open]);

  const { rows: groups, selectionDelete } = useMemo(
    () => groupOpsByRow(cs.ops),
    [cs.ops],
  );
  const realRowIds = useMemo(
    () => groups.filter((g) => !g.isNew).map((g) => g.rowId),
    [groups],
  );
  // New rows with cells need the column names too.
  const newRowsHaveCells = groups.some(
    (g) =>
      g.isNew && g.items.some((i) => Object.keys(i.cells ?? {}).length > 0),
  );
  // Only names rows, columns and splits in the list. A version that can't be
  // read (an older one without saved rows) falls back to the grid's own
  // labels; it does not block Save, so it raises no error.
  const lookup = useVersionRows(datasetId, latest?.id, realRowIds, {
    enabled:
      open &&
      Boolean(latest?.id) &&
      (realRowIds.length > 0 || newRowsHaveCells),
    retry: false,
    meta: SHOWN_INLINE,
  });
  const rowsById = useMemo(
    () => new Map((lookup.data?.rows ?? []).map((r) => [r.row_id, r])),
    [lookup.data],
  );
  const columnsById = useMemo(
    () => new Map((lookup.data?.columns ?? []).map((c) => [c.id, c])),
    [lookup.data],
  );
  const splitsById = useMemo(
    () => new Map((lookup.data?.splits ?? []).map((s) => [s.id, s])),
    [lookup.data],
  );

  const newRowNumber = useCallback(
    (tempId) => {
      const i = cs.newRowIds.indexOf(tempId);
      return i >= 0 ? i + 1 : null;
    },
    [cs.newRowIds],
  );
  // The row number and column name the grid shows now (renames made in this
  // unsaved session included); the saved version only fills in the rest.
  const rowLabel = useCallback(
    (rowId) =>
      rowLabelFor(rowId, {
        gridApi: gridApiOf(gridRef),
        rowsById,
        newRowNumber,
      }),
    // `open`: a rename made while the dialog was closed shows on the next open.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [gridRef, rowsById, newRowNumber, open],
  );
  const columnName = useCallback(
    (id) =>
      columnLabel(id, {
        gridApi: gridApiOf(gridRef),
        columnsById,
        createdCols,
      }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [gridRef, columnsById, createdCols, open],
  );
  const splitOf = useCallback(
    (id) => splitsById.get(id) ?? { id, name: "split", color: "grey" },
    [splitsById],
  );

  const autoDescription = useMemo(
    () =>
      describeChangeSet(cs.ops, {
        rowLabel,
        columnName,
        splitName: (id) => splitOf(id).name,
        actorName: user?.name ?? user?.full_name ?? null,
      }),
    [cs.ops, rowLabel, columnName, splitOf, user],
  );

  const tagValue = tag.trim();
  const tagProblem = tagError(tagValue);
  const tagHelp = tagProblem ?? tagMoveText(tagValue, versions, nextNumber);

  const doSave = useCallback(async () => {
    if (!cs.hasPending || tagProblem || save.isPending) return;
    setError(null);
    try {
      const operations = cs.toOperations();
      const gridApi = gridApiOf(gridRef);
      const result = await save.mutateAsync({
        base_version_id: baseId,
        description: description.trim() || autoDescription,
        ...(tagValue ? { tag: tagValue } : {}),
        operations,
      });
      // The save returns no cell values. Keep the submitted edits in the
      // loaded rows before onSaved clears the pending overlay and refreshes.
      if (
        gridApi &&
        gridApi === gridApiOf(gridRef) &&
        !gridApi.isDestroyed?.()
      ) {
        const updates = new Map();
        for (const op of operations) {
          if (op.op !== "update_cell") continue;
          const row = gridApi.getRowNode(op.row_id);
          if (!row?.data) continue;
          const data = updates.get(row) ?? { ...row.data };
          data[op.column_id] = {
            ...data[op.column_id],
            cell_value: op.value,
          };
          updates.set(row, data);
        }
        updates.forEach((data, row) => row.updateData(data));
      }
      setConflict(false);
      // integration: the columns added with these changes are kept (not pending).
      useCreatedColumnsStore.getState().clear(datasetId);
      onSaved?.(result?.version, result);
    } catch (e) {
      if (e?.isVersionConflict) setConflict(true);
      else if (e?.schemaViolations) setViolations(e.schemaViolations);
      else setError(saveErrorText(e));
    }
  }, [
    cs,
    tagProblem,
    save,
    baseId,
    description,
    autoDescription,
    tagValue,
    onSaved,
    datasetId,
    gridRef,
  ]);

  const reloadAndReapply = useCallback(async () => {
    const res = await refetchVersions();
    const fresh = latestOf(res.data ?? []);
    if (fresh) {
      cs.setBaseVersion(fresh.id);
      setRebasedOn(fresh.number);
    }
    setConflict(false);
  }, [refetchVersions, cs]);

  const onKeyDown = (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
      e.preventDefault();
      doSave();
    }
  };

  const countsText = pendingCountsText(cs.counts);
  const hasCellDiffs = cs.ops.some((o) => o.op === "update_cell");

  return (
    <ClosableDialog
      open={open}
      onClose={save.isPending ? undefined : onClose}
      maxWidth={false}
      onKeyDown={onKeyDown}
      PaperProps={{
        sx: {
          width: 720,
          maxWidth: "calc(100vw - 32px)",
          // Dark: a hairline border sets the dialog off from the page.
          border: (t) => (t.palette.mode === "dark" ? "1px solid" : 0),
          borderColor: "border.default",
          ...BRAND_FOCUS_SX,
        },
      }}
    >
      {save.isPending && (
        <IconButton
          size="small"
          aria-label="Close"
          disabled
          sx={{
            position: "absolute",
            top: 12,
            right: 12,
            zIndex: 1,
            color: "text.secondary",
          }}
        >
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      )}
      <DialogTitle sx={{ p: 2, pb: 1 }}>
        <Stack direction="row" alignItems="center" gap={1}>
          <Typography typography="m2" fontWeight="fontWeightBold">
            Save version
          </Typography>
          <VersionNumber number={nextNumber} />
          <Box sx={{ flex: 1 }} />
        </Stack>
        <Typography typography="s2" color="text.secondary" sx={{ mt: 0.25 }}>
          {countsText || "No changes"}
          {rebasedOn
            ? ` · re-applied on top of v${rebasedOn}`
            : base
              ? ` · on top of v${base.number}`
              : ""}
        </Typography>
      </DialogTitle>

      <DialogContent sx={{ px: 2, pb: 1 }}>
        {conflict && (
          <Alert
            severity="warning"
            sx={{ mb: 1.5 }}
            action={
              <Button color="inherit" size="small" onClick={reloadAndReapply}>
                Reload latest and re-apply
              </Button>
            }
          >
            Someone saved v{nextNumber} while you were editing. Your changes are
            kept.
          </Alert>
        )}
        {error && (
          <Alert severity="error" sx={{ mb: 1.5 }}>
            {error}
          </Alert>
        )}
        {violations?.length > 0 && (
          <Alert
            severity="error"
            sx={{ mb: 1.5 }}
            data-testid="save-schema-violations"
            action={
              <Stack direction="row" gap={0.5}>
                {isSurfaceShown("dataset.filtersSystem.pills") && (
                  <Button
                    color="inherit"
                    size="small"
                    onClick={() => {
                      gridView.setRowIds(
                        [
                          ...new Set(
                            violations.map((v) => v.row_id ?? v.temp_id),
                          ),
                        ],
                        "Schema",
                      );
                      onClose?.();
                    }}
                  >
                    Show
                  </Button>
                )}
                <Button
                  color="inherit"
                  size="small"
                  onClick={() => {
                    violations.forEach((v) =>
                      v.row_id
                        ? cs.revert(v.row_id, v.column_id)
                        : cs.revert(v.temp_id),
                    );
                    setViolations(null);
                  }}
                >
                  Revert these
                </Button>
              </Stack>
            }
          >
            <Typography typography="s2" fontWeight={600}>
              {`${violations.length} ${violations.length === 1 ? "change doesn't" : "changes don't"} match the schema`}
            </Typography>
            {violations.slice(0, 6).map((v) => (
              <Typography
                key={`${v.row_id ?? v.temp_id}-${v.path}`}
                typography="s3"
                component="div"
              >
                {`${v.row_label}: ${v.message}`}
              </Typography>
            ))}
          </Alert>
        )}

        <Stack direction="row" alignItems="center" sx={{ mb: 0.75 }}>
          <Typography sx={sectionLabelSx}>Changes</Typography>
          <Box sx={{ flex: 1 }} />
          {hasCellDiffs && <TextDiffLegend variant="changes" />}
        </Stack>
        <ChangeList>
          {!cs.hasPending && (
            <Typography typography="s1" color="text.secondary" sx={{ p: 2 }}>
              Every change was reverted. Nothing to save.
            </Typography>
          )}
          {selectionDelete && (
            <Box sx={{ px: 1.5, py: 1 }}>
              <ChangeItem
                label="Rows"
                onRevert={() => cs.revert(selectionDelete.opId)}
              >
                All rows matching the current filter · deleted
              </ChangeItem>
            </Box>
          )}
          {groups.map((g) => (
            <Box key={g.rowId} sx={{ px: 1.5, py: 1 }}>
              <Stack direction="row" alignItems="center" gap={1}>
                {lookup.isLoading && !g.isNew ? (
                  <Skeleton width={64} height={20} />
                ) : (
                  <Typography typography="s1" fontWeight="fontWeightSemiBold">
                    {rowLabel(g.rowId)}
                  </Typography>
                )}
                {g.isNew && <KindBadge kind="new" />}
                <Box sx={{ flex: 1 }} />
              </Stack>
              {g.items.map((item) => {
                if (item.kind === "cell")
                  return (
                    <ChangeItem
                      key={item.opId}
                      label={columnName(item.columnId)}
                      onRevert={() => cs.revert(item.opId)}
                    >
                      <CellValueChange
                        before={item.before}
                        after={item.after}
                      />
                    </ChangeItem>
                  );
                if (item.kind === "metadata")
                  return (
                    <ChangeItem
                      key={item.opId}
                      label="Row metadata"
                      onRevert={() => cs.revert(item.opId)}
                    >
                      <TextDiff
                        from={item.before ?? {}}
                        to={item.after ?? {}}
                        kind="json"
                      />
                    </ChangeItem>
                  );
                if (item.kind === "splits")
                  return (
                    <ChangeItem
                      key={`${item.opId}-${g.rowId}`}
                      label="Splits"
                      onRevert={() => cs.revert(item.opId)}
                    >
                      <SplitDelta
                        add={item.add}
                        remove={item.remove}
                        splitOf={splitOf}
                      />
                    </ChangeItem>
                  );
                if (item.kind === "added") {
                  const filled = Object.entries(item.cells).filter(
                    ([, v]) => v != null && v !== "",
                  );
                  return (
                    <ChangeItem
                      key={item.opId}
                      label="Added"
                      onRevert={() => cs.revert(item.opId)}
                      revertLabel="Remove"
                    >
                      {filled.length ? (
                        filled.slice(0, 3).map(([col, v]) => (
                          <Stack
                            key={col}
                            direction="row"
                            gap={0.5}
                            alignItems="center"
                            sx={{ minWidth: 0 }}
                          >
                            <Typography
                              typography="s2"
                              color="text.secondary"
                              noWrap
                              sx={{ flexShrink: 0, maxWidth: "40%" }}
                            >
                              {columnName(col)}:
                            </Typography>
                            <ValueLine value={v} />
                          </Stack>
                        ))
                      ) : (
                        <Typography typography="s2" color="text.secondary">
                          Blank row
                        </Typography>
                      )}
                      {item.splitIds.length > 0 && (
                        <Box sx={{ mt: 0.5 }}>
                          <SplitDelta
                            add={item.splitIds}
                            remove={[]}
                            splitOf={splitOf}
                          />
                        </Box>
                      )}
                    </ChangeItem>
                  );
                }
                if (item.kind === "status")
                  return (
                    <ChangeItem
                      key={`${item.opId}-${g.rowId}`}
                      label="Status"
                      onRevert={() => cs.revert(item.opId)}
                    >
                      <Typography typography="s2">
                        {ROW_STATUS_LABEL[item.status] ?? item.status}
                        {item.reason ? (
                          <Box
                            component="span"
                            sx={{ color: "text.secondary" }}
                          >
                            {` · ${item.reason}`}
                          </Box>
                        ) : null}
                      </Typography>
                    </ChangeItem>
                  );
                if (item.kind === "tags")
                  return (
                    <ChangeItem
                      key={`${item.opId}-${g.rowId}`}
                      label="Tags"
                      onRevert={() => cs.revert(item.opId)}
                    >
                      <Typography typography="s2">
                        {[
                          item.add.length ? `+ ${item.add.join(", ")}` : null,
                          item.remove.length
                            ? `− ${item.remove.join(", ")}`
                            : null,
                        ]
                          .filter(Boolean)
                          .join(" · ")}
                      </Typography>
                    </ChangeItem>
                  );
                if (item.kind === "deleted") {
                  const row = rowsById.get(g.rowId);
                  const first = row
                    ? (lookup.data?.columns ?? [])
                        .map((c) => cellText(row[c.id]))
                        .find((v) => v)
                    : null;
                  return (
                    <ChangeItem
                      key={`${item.opId}-${g.rowId}`}
                      label="Deleted"
                      onRevert={() => cs.revert(g.rowId)}
                      revertLabel="Restore"
                    >
                      <Typography
                        typography="s2"
                        color="text.secondary"
                        sx={{ textDecoration: "line-through" }}
                        noWrap
                      >
                        {first ? shortValue(first) : "Row and its values"}
                      </Typography>
                    </ChangeItem>
                  );
                }
                return null;
              })}
            </Box>
          ))}
        </ChangeList>

        <Typography sx={{ ...sectionLabelSx, mt: 2, mb: 0.75 }}>
          Description
        </Typography>
        <TextField
          fullWidth
          size="small"
          multiline
          minRows={2}
          maxRows={4}
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          placeholder={autoDescription}
          helperText={
            description.trim()
              ? " "
              : "Leave it empty to save the suggested description."
          }
          inputProps={{ maxLength: 500, "aria-label": "Description" }}
          // RV#36: focus lands in the description; ⌘↵ saves from here.
          autoFocus
        />

        <Typography sx={{ ...sectionLabelSx, mt: 1, mb: 0.75 }}>
          Tag this version (optional)
        </Typography>
        <Autocomplete
          freeSolo
          size="small"
          options={allTags(versions)}
          inputValue={tag}
          onInputChange={(_, v) => setTag((v ?? "").toLowerCase())}
          renderInput={(params) => (
            <TextField
              {...params}
              placeholder="e.g. golden-v4"
              error={Boolean(tagProblem)}
              helperText={
                tagHelp ??
                "A tag names one version. Experiments keep the version they ran on."
              }
              inputProps={{ ...params.inputProps, "aria-label": "Tag" }}
            />
          )}
        />
      </DialogContent>

      <DialogActions sx={{ px: 2, pb: 2, pt: 1, flexWrap: "wrap" }}>
        <FooterNote>
          {createdCols.length
            ? `Generated columns are not versioned; ${createdColumnsText(
                createdCols,
              )} ${createdCols.length === 1 ? "was" : "were"} added now and stay${
                createdCols.length === 1 ? "s" : ""
              } as ${createdCols.length === 1 ? "it is" : "they are"}.`
            : "Generated columns are not versioned."}
        </FooterNote>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={onClose}
          disabled={save.isPending}
          sx={{ px: 3 }}
        >
          Cancel
        </Button>
        <CustomTooltip
          show
          size="small"
          placement="top"
          arrow
          disableInteractive
          title={
            <KeyHintTitle
              title={`Save v${nextNumber ?? ""} with these changes`}
              keys={["mod+enter"]}
            />
          }
        >
          <span>
            <LoadingButton
              size="small"
              variant="contained"
              color="primary"
              loading={save.isPending}
              disabled={!cs.hasPending || Boolean(tagProblem) || conflict}
              onClick={doSave}
              sx={{ px: 2, gap: 1 }}
              data-testid="save-version-submit"
            >
              Save version
              {!phone && (
                <KeyCap
                  sx={{
                    height: 18,
                    minWidth: 18,
                    px: 0.5,
                    typography: "s3",
                    bgcolor: "transparent",
                    borderColor: "currentColor",
                    color: "inherit",
                    opacity: 0.8,
                  }}
                >
                  {localiseCap("⌘↵")}
                </KeyCap>
              )}
            </LoadingButton>
          </span>
        </CustomTooltip>
      </DialogActions>
    </ClosableDialog>
  );
};

SaveVersionDialog.propTypes = {
  open: PropTypes.bool,
  datasetId: PropTypes.string,
  onClose: PropTypes.func,
  onSaved: PropTypes.func,
};

export default SaveVersionDialog;
