import PropTypes from "prop-types";
import {
  Fragment,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  Box,
  Table,
  TableBody,
  tableBodyClasses,
  tableCellClasses,
  tableHeadClasses,
  tableRowClasses,
  useMediaQuery,
} from "@mui/material";
import { useEventCallback } from "@mui/material/utils";

import {
  CLOSED_GROUP_VIEW,
  GROUP_BAND_PX,
  HEAD_ROW_PX,
  LIVE_CALL_STATUSES,
  TRACE_CELL_KEYS,
  defaultTraceColumns,
} from "./traceTable.constants";
import TraceGroupHeaderRow from "./TraceGroupHeaderRow";
import TraceRow from "./TraceRow";
import TraceTableHead from "./TraceTableHead";

// The theme hides every border on a table's last row, which here is the head
// row and the final call row. The column dividers are cell left borders, so put
// those back, the head's bottom line, and the body's last bottom line, which
// closes the table when its rows don't fill the scroll box. Separate borders,
// because collapsed ones stay behind when the head and group rows stick.
const lastRowDividersSx = {
  minWidth: 1000,
  tableLayout: "auto",
  borderCollapse: "separate",
  borderSpacing: 0,
  [`& .${tableRowClasses.root}:last-of-type .${tableCellClasses.root}:not(:first-of-type)`]:
    { borderLeftColor: "divider" },
  [`& .${tableHeadClasses.root} .${tableCellClasses.root}, & .${tableBodyClasses.root} .${tableRowClasses.root}:last-of-type .${tableCellClasses.root}`]:
    { borderBottomColor: "divider" },
};

const NO_SUB_GOALS = [];

/**
 * The per-call traces, as a grouped table. Real data only: rows read the mapped
 * `RunTask` scalars (no mock derivations); each evaluation renders as a heat-
 * tinted score column. Row-click opens the call; past results are read-only.
 */
export default function TraceTable({
  groups,
  rows = null,
  evals,
  subGoalEvals = NO_SUB_GOALS,
  firstColumnLabel = "Run details",
  onOpen,
  columns,
  activeCallId = null,
  scrollRef,
  groupView: groupViewProp,
  onGroupViewChange,
  expandedForRef: expandedForRefProp,
  runActive = false,
  renderEvalHeaderAction = null,
  selection = null,
  chatRun = false,
  isBenchmark = false,
}) {
  // A parent that unmounts this table (a filter's loading or empty state)
  // passes the open/closed groups in, so they survive the remount. Without
  // one, the table keeps them itself.
  const [ownGroupView, setOwnGroupView] = useState(CLOSED_GROUP_VIEW);
  const groupView = onGroupViewChange
    ? groupViewProp ?? CLOSED_GROUP_VIEW
    : ownGroupView;
  const setGroupView = onGroupViewChange || setOwnGroupView;
  const activeRowRef = useRef(null);
  // The call already expanded for, so a group the user collapses afterwards
  // stays collapsed across refetches.
  const ownExpandedForRef = useRef(null);
  const expandedForRef = expandedForRefProp || ownExpandedForRef;
  // The rows and group rows are memoised, so what they are handed keeps its
  // identity until it changes.
  const visible = useMemo(() => columns || defaultTraceColumns(), [columns]);
  const show = useCallback((key) => visible.has(key), [visible]);
  const cellKeys = useMemo(() => TRACE_CELL_KEYS.filter(show), [show]);
  const showSubGoalEvals = show("subGoalEvals");
  const scoredColumns = useMemo(
    () => [
      ...(showSubGoalEvals
        ? subGoalEvals.map((column) => ({ ...column, kind: "sub_goal" }))
        : []),
      ...evals,
    ],
    [showSubGoalEvals, subGoalEvals, evals],
  );
  const openRow = useEventCallback((task) => onOpen?.(task));
  // The server's group figures can't tell a call still running from one with no
  // value. So a group counts as still coming while one of its calls here is
  // live, or, while the run goes on, while some of its calls are on other pages.
  const groupLive = (g) =>
    g.rows.some((t) => LIVE_CALL_STATUSES.has(t.executionStatus)) ||
    (runActive && g.rows.length < g.count);

  const isOpen = (label) => groupView.all || groupView.expanded.has(label);
  // Closing a group ends Expand all, but the groups it opened stay open.
  const toggleGroup = useEventCallback((label) =>
    setGroupView((prev) => {
      const expanded = new Set(prev.expanded);
      if (prev.all || expanded.has(label)) {
        if (prev.all) groups.forEach((g) => expanded.add(g.label));
        expanded.delete(label);
        return { all: false, expanded };
      }
      expanded.add(label);
      return { ...prev, expanded };
    }),
  );
  // Under Expand all, groups that turn up from another filter or page open
  // too. Record them, so closing one later leaves these open.
  useEffect(() => {
    if (!groupView.all || groups.every((g) => groupView.expanded.has(g.label)))
      return;
    setGroupView((prev) =>
      prev.all
        ? {
            ...prev,
            expanded: new Set([
              ...prev.expanded,
              ...groups.map((g) => g.label),
            ]),
          }
        : prev,
    );
  }, [groupView, groups, setGroupView]);
  // The open call's row must be visible: expand its group once per call, then
  // bring the row into view.
  // A scenario row stays the open row while any of its trials is open.
  const isActive = (row) =>
    !!activeCallId &&
    (row.id === activeCallId ||
      !!row.trials?.some((trial) => trial.callId === activeCallId));
  const activeGroupLabel = activeCallId
    ? groups.find((g) => g.rows.some(isActive))?.label
    : undefined;
  useEffect(() => {
    if (!activeGroupLabel || expandedForRef.current === activeCallId) return;
    expandedForRef.current = activeCallId;
    setGroupView((prev) =>
      prev.all || prev.expanded.has(activeGroupLabel)
        ? prev
        : { ...prev, expanded: new Set([...prev.expanded, activeGroupLabel]) },
    );
  }, [activeCallId, activeGroupLabel, expandedForRef, setGroupView]);
  // Its row only mounts once its group expands, so scroll again when that
  // happens — not just when the call changes.
  const activeGroupCollapsed = !isOpen(activeGroupLabel);
  useEffect(() => {
    activeRowRef.current?.scrollIntoView?.({ block: "nearest" });
  }, [activeCallId, activeGroupLabel, activeGroupCollapsed]);

  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const renderRow = (t, groupOpen) => (
    <TraceRow
      key={t.id}
      task={t}
      cellKeys={cellKeys}
      scoredColumns={scoredColumns}
      onOpen={onOpen ? openRow : undefined}
      active={isActive(t)}
      activeRowRef={activeRowRef}
      tickColumn={!!selection}
      canTick={!!selection?.canSelect(t)}
      ticked={!!selection?.isSelected(t.id)}
      onTick={selection?.onToggle}
      groupOpen={groupOpen}
      reduceMotion={reduceMotion}
      chatRun={chatRun}
      isBenchmark={isBenchmark}
    />
  );

  // The table scrolls both ways in its own box, so the head and group rows
  // stick to it rather than to the page.
  return (
    <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
      <Box ref={scrollRef} sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
        <Table size="small" sx={lastRowDividersSx}>
          <TraceTableHead
            cellKeys={cellKeys}
            scoredColumns={scoredColumns}
            evals={evals}
            firstColumnLabel={firstColumnLabel}
            renderEvalHeaderAction={renderEvalHeaderAction}
            selection={selection}
            isBenchmark={isBenchmark}
          />
          <TableBody>
            {rows
              ? rows.map((t) => renderRow(t))
              : groups.map((g) => {
                  const open = isOpen(g.label);
                  const tick = selection?.groupState(g);
                  return (
                    <Fragment key={g.label}>
                      <TraceGroupHeaderRow
                        group={g}
                        loading={groupLive(g)}
                        collapsed={!open}
                        onToggle={toggleGroup}
                        top={GROUP_BAND_PX + HEAD_ROW_PX}
                        show={show}
                        showEvals={scoredColumns.length > 0}
                        evals={scoredColumns}
                        leadingCell={!!selection}
                        canTick={tick?.selectable}
                        ticked={tick?.checked}
                        partlyTicked={tick?.indeterminate}
                        onTick={selection?.onToggleGroup}
                        chatRun={chatRun}
                        isBenchmark={isBenchmark}
                      />
                      {g.rows.map((t) => renderRow(t, open))}
                    </Fragment>
                  );
                })}
          </TableBody>
        </Table>
      </Box>
    </Box>
  );
}
TraceTable.propTypes = {
  groups: PropTypes.array.isRequired,
  rows: PropTypes.array,
  evals: PropTypes.array.isRequired,
  subGoalEvals: PropTypes.array,
  // The head of the first column: the axis the rows are grouped by.
  firstColumnLabel: PropTypes.string,
  onOpen: PropTypes.func,
  columns: PropTypes.instanceOf(Set),
  activeCallId: PropTypes.string,
  scrollRef: PropTypes.oneOfType([PropTypes.func, PropTypes.object]),
  // Which groups are open: `all` while Expand all is on, plus the labels
  // opened. Pass both, or neither and the table keeps its own.
  groupView: PropTypes.shape({
    all: PropTypes.bool,
    expanded: PropTypes.instanceOf(Set),
  }),
  onGroupViewChange: PropTypes.func,
  expandedForRef: PropTypes.shape({ current: PropTypes.any }),
  runActive: PropTypes.bool,
  // Optional per-eval node shown after the eval's name in its header cell.
  renderEvalHeaderAction: PropTypes.func,
  // Present when calls can be ticked: adds a checkbox column. `canSelect`
  // decides per call; the page box covers this page's selectable calls.
  selection: PropTypes.shape({
    isSelected: PropTypes.func.isRequired,
    canSelect: PropTypes.func.isRequired,
    onToggle: PropTypes.func.isRequired,
    onTogglePage: PropTypes.func.isRequired,
    groupState: PropTypes.func.isRequired,
    onToggleGroup: PropTypes.func.isRequired,
    pageChecked: PropTypes.bool,
    pageIndeterminate: PropTypes.bool,
    pageSelectable: PropTypes.bool,
  }),
  chatRun: PropTypes.bool,
  isBenchmark: PropTypes.bool,
};
