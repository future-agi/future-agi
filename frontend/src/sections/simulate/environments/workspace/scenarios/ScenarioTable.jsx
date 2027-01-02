import PropTypes from "prop-types";
import { Fragment, useMemo, useState } from "react";
import { Table, TableBody } from "@mui/material";
import { useEventCallback } from "@mui/material/utils";

import ScenarioBatchRow from "./ScenarioBatchRow";
import ScenarioGroupBand from "./ScenarioGroupBand";
import ScenarioTableHead from "./ScenarioTableHead";
import ScenarioTableRow from "./ScenarioTableRow";
import {
  FILLER,
  FIXED_WIDTHS,
  useScenarioColumnWidths,
} from "./scenarioColumnWidths";
import { HEAD_OFFSET } from "./scenarioTable.styles";
import {
  ROW_HEIGHTS,
  isUnsavedAddition,
  rowSourceLabel,
} from "./scenarios.constants";
import { BATCH_SHAPE, GROUP_SHAPE, SCENARIO_SHAPE } from "./scenarios.shapes";
import useScenarioTableSelection from "./useScenarioTableSelection";

const LOCK_TOOLTIP = "Fork this environment to edit.";
const COLUMNS = [
  "#",
  "Scenario",
  "Actor",
  "Suites",
  "Sub-goals",
  "Must pass",
  "Recent runs",
  "Brief",
  "Passes when",
  FILLER,
  "",
];

// The page passes new handlers on every render, which would render every
// memoised row. This one keeps its identity and calls the latest; without a
// handler it stays undefined, which hides or disables the row's control.
const useRowHandler = (handler) => {
  const stable = useEventCallback((arg) => handler?.(arg));
  return handler ? stable : undefined;
};

export default function ScenarioTable({
  rows,
  groups,
  onEdit,
  onRemove,
  onOpen,
  onHideGroup,
  onToggleMustPass,
  onValidateRow,
  onArchiveRow,
  mustPassDisabled = false,
  selectedIds,
  onSelectionChange,
  selection,
  pageIds,
  onTogglePage,
  locked = false,
  editLocked = locked,
  lockTooltip = LOCK_TOOLTIP,
  rowHeight = "Short",
  envId,
  worldSurface = null,
  batch = null,
  total,
  isValidating,
  isBenchmark = false,
  showHeader = true,
  headerOnly = false,
  stickyTop,
  hideBatchRow = false,
  columnWidths,
}) {
  const [batchOpen, setBatchOpen] = useState(true);
  const localColumnWidths = useScenarioColumnWidths();
  const { widths, resizeHandlers, saveWidths } =
    columnWidths || localColumnWidths;

  const sections = useMemo(
    () =>
      groups?.length ? groups : [{ id: "all", label: null, rows: rows || [] }],
    [groups, rows],
  );
  const allIds = useMemo(
    () =>
      sections.flatMap((s) => (s.rows || []).map((r) => r.id)).filter(Boolean),
    [sections],
  );
  const { isChecked, toggle, allChecked, someChecked, toggleAll } =
    useScenarioTableSelection({
      allIds,
      selection,
      pageIds,
      onTogglePage,
      selectedIds,
      onSelectionChange,
    });

  const openRow = useRowHandler(onOpen);
  const editRow = useRowHandler(onEdit);
  const removeRow = useRowHandler(onRemove);
  const toggleMustPass = useRowHandler(onToggleMustPass);
  const validateRow = useRowHandler(onValidateRow);
  const archiveRow = useRowHandler(onArchiveRow);
  const hideGroup = useRowHandler(onHideGroup);

  const showLegacyBatchRow = Boolean(batch) && !hideBatchRow;
  const shownSections = showLegacyBatchRow && !batchOpen ? [] : sections;
  const columns = locked ? COLUMNS : ["select", ...COLUMNS];
  const widthOf = (h) => widths[h] ?? FIXED_WIDTHS[h] ?? 0;
  const tableWidth = columns.reduce((sum, h) => sum + widthOf(h), 0);
  const groupTopOffset =
    typeof stickyTop === "number" ? stickyTop : showHeader ? HEAD_OFFSET : 0;

  return (
    <Table
      size="small"
      sx={{
        tableLayout: "fixed",
        // A % width makes Chrome size the table as 1,000,000px inside a
        // max-content parent, so set the px width and stretch with minWidth.
        width: tableWidth,
        minWidth: "100%",
        borderCollapse: "separate",
        borderSpacing: 0,
      }}
    >
      <colgroup>
        {columns.map((columnName, columnIndex) => (
          <col
            key={columnName || columnIndex}
            style={
              columnName === FILLER ? undefined : { width: widthOf(columnName) }
            }
          />
        ))}
      </colgroup>

      {(showHeader || headerOnly) && (
        <ScenarioTableHead
          columns={columns}
          widthOf={widthOf}
          resizeHandlers={resizeHandlers}
          onResizeEnd={saveWidths}
          locked={locked}
          allChecked={allChecked}
          someChecked={someChecked}
          onToggleAll={toggleAll}
        />
      )}

      {!headerOnly && (
        <TableBody>
          {showLegacyBatchRow && (
            <ScenarioBatchRow
              batch={batch}
              rows={rows || []}
              total={total ?? allIds.length}
              colSpan={columns.length}
              open={batchOpen}
              onToggle={() => setBatchOpen((was) => !was)}
            />
          )}
          {shownSections.map((section) => (
            <Fragment key={section.id}>
              {Boolean(section.label) && (
                <ScenarioGroupBand
                  groupId={section.id}
                  label={section.label}
                  count={section.totalInGroup ?? section.rows.length}
                  colSpan={columns.length}
                  top={groupTopOffset}
                  onHide={hideGroup}
                />
              )}
              {section.rows.map((row) => (
                <ScenarioTableRow
                  key={row.id}
                  row={row}
                  rowHeight={ROW_HEIGHTS[rowHeight] ? rowHeight : "Short"}
                  locked={locked}
                  checked={!isUnsavedAddition(row) && isChecked(row.id)}
                  onToggle={toggle}
                  editLocked={editLocked}
                  lockTooltip={lockTooltip}
                  mustPassDisabled={mustPassDisabled}
                  sourceLabel={rowSourceLabel(row, batch)}
                  validating={Boolean(isValidating?.(row))}
                  isBenchmark={isBenchmark}
                  envId={envId}
                  worldSurface={worldSurface}
                  onOpen={openRow}
                  onEdit={editRow}
                  onToggleMustPass={toggleMustPass}
                  onValidate={validateRow}
                  onArchive={archiveRow}
                  onRemove={removeRow}
                />
              ))}
            </Fragment>
          ))}
        </TableBody>
      )}
    </Table>
  );
}

ScenarioTable.propTypes = {
  rows: PropTypes.arrayOf(SCENARIO_SHAPE).isRequired,
  groups: PropTypes.arrayOf(GROUP_SHAPE),
  onEdit: PropTypes.func,
  onRemove: PropTypes.func,
  onOpen: PropTypes.func,
  onHideGroup: PropTypes.func,
  selectedIds: PropTypes.arrayOf(PropTypes.string),
  onSelectionChange: PropTypes.func,
  selection: PropTypes.shape({
    isSelected: PropTypes.func.isRequired,
    toggle: PropTypes.func.isRequired,
    pageState: PropTypes.func.isRequired,
  }),
  pageIds: PropTypes.arrayOf(PropTypes.string),
  onTogglePage: PropTypes.func,
  locked: PropTypes.bool,
  editLocked: PropTypes.bool,
  lockTooltip: PropTypes.string,
  rowHeight: PropTypes.string,
  envId: PropTypes.string,
  worldSurface: PropTypes.object,
  batch: BATCH_SHAPE,
  total: PropTypes.number,
  onToggleMustPass: PropTypes.func,
  onValidateRow: PropTypes.func,
  onArchiveRow: PropTypes.func,
  mustPassDisabled: PropTypes.bool,
  isValidating: PropTypes.func,
  isBenchmark: PropTypes.bool,
  showHeader: PropTypes.bool,
  headerOnly: PropTypes.bool,
  stickyTop: PropTypes.number,
  hideBatchRow: PropTypes.bool,
  columnWidths: PropTypes.shape({
    widths: PropTypes.object.isRequired,
    resizeHandlers: PropTypes.object.isRequired,
    saveWidths: PropTypes.func.isRequired,
  }),
};
