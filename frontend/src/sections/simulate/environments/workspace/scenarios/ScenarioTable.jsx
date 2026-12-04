import PropTypes from "prop-types";
import ScenarioTagCell from "./ScenarioTagCell";
import ScenarioBatchRow from "./ScenarioBatchRow";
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
  Stack,
  Typography,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  IconButton,
  Tooltip,
  Checkbox,
} from "@mui/material";

import Iconify from "src/components/iconify";
import DraggableColResizer from "src/components/draggable-col-resizer";
import { getStorage, setStorage } from "src/hooks/use-local-storage";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import {
  ClampCell,
  SourceChip,
  SubTasksCell,
  TruncTooltip,
  UnsavedMark,
  LifecycleMark,
} from "./ScenarioTableCells";
import {
  ROW_HEIGHTS,
  SCENARIOS_COPY,
  isArchived,
  isUnsavedAddition,
  removeTitle,
  rowSourceLabel,
  unsavedCheckboxProps,
} from "./scenarios.constants";
import { personaSubline } from "./personaLabels";
import { BATCH_SHAPE, GROUP_SHAPE, SCENARIO_SHAPE } from "./scenarios.shapes";
import SurfaceTaskChips from "./SurfaceTaskChips";

// A seeded-from-template env is read-only until forked; every mutating control
// on the table carries this on a tooltip so the disabled state reads as
// intentional rather than broken.
const LOCK_TOOLTIP = "Fork this environment to edit.";

// Body cells pinned to an edge need an opaque base (rows scroll under them)
// and the row's hover tint layered on top. The actions column on the right is
// set off by a hairline; the checkbox column sits flat beside the row.
const pinnedBodyCellSx = (side, offset = 0) => ({
  position: "sticky",
  [side]: offset,
  zIndex: 1,
  bgcolor: "background.paper",
  ...(side === "right" && {
    borderLeft: "1px solid",
    borderLeftColor: "divider",
  }),
  transition: "background-image 120ms ease",
  ".MuiTableRow-hover:hover &": {
    backgroundImage: (t) =>
      `linear-gradient(${t.palette.action.hover}, ${t.palette.action.hover})`,
  },
});
const pinnedSelectCellSx = {
  ...pinnedBodyCellSx("left"),
  pl: 1.5,
  verticalAlign: "top",
};

// Height of the sticky column-header row, set on its cells. The group headers
// pin at this offset so they rest just under it, not on top.
const HEAD_OFFSET = TABLE_HEADER_HEIGHT.default;

const WIDTHS_KEY = "simulate:scenario-table:column-widths";
const DEFAULT_WIDTHS = {
  Scenario: 280,
  Persona: 200,
  Tags: 200,
  "Sub-goals": 260,
  Brief: 320,
  "Passes when": 320,
};
const HEADER_TIPS = { Brief: SCENARIOS_COPY.briefTip };
const FIXED_WIDTHS = { select: 48, "#": 44, "": 96 };
const FILLER = "filler";
const edgeLine = (color) => ({
  backgroundColor: "transparent",
  "&::after": { bgcolor: color },
});
const RESIZE_HANDLE_SX = {
  position: "absolute",
  top: 0,
  right: 0,
  bottom: 0,
  width: 6,
  height: "auto",
  mx: 0,
  borderRadius: 0,
  "&::after": {
    content: '""',
    position: "absolute",
    top: 0,
    bottom: 0,
    right: 0,
    width: "1px",
    bgcolor: "transparent",
    transition: "background-color 120ms",
  },
  "&:hover": edgeLine("border.hover"),
  "&:active": edgeLine("border.active"),
};

function readWidths() {
  const saved = getStorage(WIDTHS_KEY) || {};
  return Object.fromEntries(
    Object.entries(DEFAULT_WIDTHS).map(([key, width]) => [
      key,
      Number(saved[key]) > 0 ? Number(saved[key]) : width,
    ]),
  );
}

// The theme's checkbox, without its padding.
const selectableCheckboxSx = { p: 0 };

// Stop a click inside a cell (checkbox, row actions) from also opening the row.
const stopRowClick = (e) => e.stopPropagation();

// The per-row edit pencil opens the scenario editor through onEdit; a click
// anywhere else on the row opens it in full through onOpen. Stripped from the
// source: the twin-seed override icon (twinSeedPrompt) — twin-only, not on
// either entry path.
export default function ScenarioTable({
  rows,
  groups,
  onEdit,
  onRemove,
  onOpen,
  onHideGroup,
  selectedIds,
  onSelectionChange,
  selection,
  pageIds,
  onTogglePage,
  locked = false,
  editLocked = locked,
  lockTooltip = LOCK_TOOLTIP,
  rowHeight = "Short",
  envId = null,
  worldSurface = null,
  batch = null,
  total,
  isValidating,
}) {
  const [batchOpen, setBatchOpen] = useState(true);
  const limits = ROW_HEIGHTS[rowHeight] || ROW_HEIGHTS.Short;
  const [widths, setWidths] = useState(readWidths);
  const widthsRef = useRef(widths);
  widthsRef.current = widths;
  const resizeHandlers = useMemo(
    () =>
      Object.fromEntries(
        Object.keys(DEFAULT_WIDTHS).map((key) => [
          key,
          {
            onResize: (next) => setWidths((prev) => ({ ...prev, [key]: next })),
            getCurrentWidth: () => widthsRef.current[key],
          },
        ]),
      ),
    [],
  );
  const saveWidths = useCallback(
    () => setStorage(WIDTHS_KEY, widthsRef.current),
    [],
  );

  // Two shapes come in: pre-grouped (list-view mirror) or a flat rows array.
  // Memoised so the flat fallback doesn't allocate a fresh array each render
  // (which would re-run the selection-sync effect below every render).
  const sections = useMemo(
    () =>
      groups?.length ? groups : [{ id: "all", label: null, rows: rows || [] }],
    [groups, rows],
  );

  const shownSections = batch && !batchOpen ? [] : sections;

  const allIds = useMemo(
    () =>
      sections.flatMap((s) => (s.rows || []).map((r) => r.id)).filter(Boolean),
    [sections],
  );

  // Selection is a bulk-action affordance, not a run gate — every scenario in
  // the table runs on the next simulation regardless of checked state. So the
  // table opens with nothing selected; the checkboxes only light up when the
  // user wants to Delete or bulk-edit a group of rows together.
  //
  // Controlled from the parent (ScenariosStep) so the SelectionBar and the
  // builder chat stay in sync; falls back to internal state when unwired.
  const [internalSelected, setInternalSelected] = useState(() => new Set());
  const isControlled = Array.isArray(selectedIds);
  const selected = isControlled ? new Set(selectedIds) : internalSelected;

  const commit = (next) => {
    if (!isControlled) setInternalSelected(next);
    onSelectionChange?.(Array.from(next));
  };

  // The predicate-based selection model (useSelection) survives paging, so a
  // page of rows is the *view*, not the selection. When it's supplied, drive
  // the checkboxes off it and skip the legacy full-list bookkeeping below —
  // most importantly the id-cleanup effect, which under paging would drop every
  // selection that isn't on the current page.
  const model = selection || null;

  // Legacy path only: drop selection ids for rows that no longer exist.
  useEffect(() => {
    if (model) return;
    const cleaned = Array.from(selected).filter((id) => allIds.includes(id));
    if (cleaned.length !== selected.size) commit(new Set(cleaned));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [allIds.join("|")]);

  const toggle = (id) => {
    if (model) {
      model.toggle(id);
      return;
    }
    const next = new Set(selected);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    commit(next);
  };
  const rowChecked = (id) => (model ? model.isSelected(id) : selected.has(id));

  // Header checkbox is scoped to the visible page. In model mode its tri-state
  // comes from the page's ids and toggling escalates through the parent (which
  // knows the whole-match count); in legacy mode it selects/clears the flat list.
  const headerState = model ? model.pageState(pageIds || []) : null;
  const allChecked = model
    ? headerState.allChecked
    : allIds.length > 0 && selected.size === allIds.length;
  const someChecked = model
    ? headerState.someChecked
    : selected.size > 0 && selected.size < allIds.length;
  const toggleAll = () => {
    if (model) {
      onTogglePage?.(!allChecked);
      return;
    }
    const next = selected.size === allIds.length ? new Set() : new Set(allIds);
    commit(next);
  };

  // A locked template hides bulk-select entirely — the checkbox column and the
  // per-row checkboxes drop out, so there's no way to start a bulk action the
  // fork gate would only refuse.
  const columns = [
    ...(locked ? [] : ["select"]),
    "#",
    "Scenario",
    "Persona",
    "Tags",
    "Sub-goals",
    "Brief",
    "Passes when",
    FILLER,
    "",
  ];
  const widthOf = (h) => widths[h] ?? FIXED_WIDTHS[h] ?? 0;
  const tableWidth = columns.reduce((sum, h) => sum + widthOf(h), 0);
  const numberLeft = locked ? 0 : FIXED_WIDTHS.select;
  const pinnedLeft = { "#": numberLeft };
  const pinnedEdgeSx = {
    boxShadow: (t) => `1px 0 0 ${t.palette.divider}`,
  };

  return (
    // No own scroll wrapper: the parent (PagedScenarioViews) owns the scroll
    // container for BOTH axes. A scroll box here would become the sticky
    // containing block and the column/group headers would pin to it — a box
    // that doesn't scroll vertically — instead of the parent's bounded box.
    <Table
      size="small"
      // Separate borders (spacing 0) so the sticky <thead> cells actually pin —
      // position:sticky on table-header cells is broken under the default
      // border-collapse:collapse. Spacing 0 keeps the collapsed look.
      sx={{
        tableLayout: "fixed",
        width: "100%",
        minWidth: tableWidth,
        borderCollapse: "separate",
        borderSpacing: 0,
      }}
    >
      <TableHead>
        <TableRow
          sx={{
            "&:last-of-type .MuiTableCell-root": { borderColor: "divider" },
          }}
        >
          {columns.map((h, i) => {
            const isActions = i === columns.length - 1;
            const isSelect = h === "select";
            const resize = resizeHandlers[h];
            const tip = HEADER_TIPS[h];
            const pinLeft = pinnedLeft[h];
            return (
              <TableCell
                key={h || i}
                align={isActions ? "right" : "left"}
                padding={isSelect ? "checkbox" : "normal"}
                sx={{
                  typography: "s3",
                  fontWeight: "fontWeightMedium",
                  color: "text.subtitle",
                  bgcolor: "background.paper",
                  borderBottom: "1px solid",
                  borderColor: "divider",
                  whiteSpace: "nowrap",
                  height: HEAD_OFFSET,
                  // Sticky column header — pins to the top of the scroll box so
                  // the columns stay labelled while the rows scroll. The group
                  // headers (in the body) pin just below it (top = HEAD_OFFSET).
                  position: "sticky",
                  top: 0,
                  zIndex: 3,
                  ...(h !== FILLER && { width: widthOf(h) }),
                  ...(!isActions &&
                    h !== FILLER && { borderRight: "1px solid" }),
                  ...(pinLeft !== undefined && { left: pinLeft, zIndex: 4 }),
                  ...(isSelect && {
                    "&.MuiTableCell-paddingCheckbox": {
                      width: FIXED_WIDTHS.select,
                    },
                    // The top-left corner: sticky on both axes, above all.
                    left: 0,
                    zIndex: 4,
                  }),
                  ...(isActions && {
                    // The top-right corner: sticky on both axes, above all.
                    right: 0,
                    zIndex: 4,
                    width: 96,
                    minWidth: 96,
                    borderLeft: "1px solid",
                    borderLeftColor: "divider",
                  }),
                }}
              >
                {isSelect ? (
                  <Checkbox
                    size="small"
                    checked={allChecked}
                    indeterminate={someChecked}
                    onChange={toggleAll}
                    sx={selectableCheckboxSx}
                  />
                ) : resize ? (
                  <>
                    <Tooltip arrow title={tip || ""}>
                      <Box
                        sx={{ overflow: "hidden", textOverflow: "ellipsis" }}
                      >
                        {h}
                      </Box>
                    </Tooltip>
                    <DraggableColResizer
                      onResize={resize.onResize}
                      getCurrentWidth={resize.getCurrentWidth}
                      onResizeEnd={saveWidths}
                      minWidth={120}
                      maxWidth={800}
                      sx={RESIZE_HANDLE_SX}
                    />
                  </>
                ) : h === FILLER ? null : (
                  h
                )}
              </TableCell>
            );
          })}
        </TableRow>
      </TableHead>

      <TableBody>
        {batch && (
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
            {section.label && (
              <TableRow>
                <TableCell
                  colSpan={columns.length}
                  sx={{
                    // Pinned directly beneath the sticky column header.
                    // Opaque paper base + the group tint on top, so rows scroll
                    // cleanly under it instead of bleeding through the tint.
                    // Above the pinned checkbox and action cells, which scroll
                    // under it too.
                    position: "sticky",
                    top: HEAD_OFFSET,
                    zIndex: 2,
                    bgcolor: "background.paper",
                    backgroundImage: (t) =>
                      `linear-gradient(${t.palette.action.hover}, ${t.palette.action.hover})`,
                    borderTop: "1px solid",
                    borderBottom: "1px solid",
                    borderColor: "divider",
                    height: ROW_HEIGHT.default,
                    py: 0,
                    px: 1.5,
                  }}
                >
                  {/* Pinned to the left edge so the heading stays put while the
                      table scrolls sideways under it. */}
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={1.25}
                    sx={{ position: "sticky", left: 12, width: "fit-content" }}
                  >
                    <Typography
                      sx={{
                        typography: "m3",
                        fontWeight: "fontWeightMedium",
                        color: "text.primary",
                        flex: 1,
                        minWidth: 0,
                      }}
                    >
                      {section.label}
                    </Typography>
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "text.secondary",
                        fontVariantNumeric: "tabular-nums",
                      }}
                    >
                      {/* Under paging the header shows the whole-match count
                            (from the backend's groupCounts) even though only a
                            slice of the group is on this page. */}
                      {section.totalInGroup ?? section.rows.length}{" "}
                      {(section.totalInGroup ?? section.rows.length) === 1
                        ? "scenario"
                        : "scenarios"}
                    </Typography>
                    {onHideGroup && (
                      <Tooltip arrow title={SCENARIOS_COPY.hideGroup}>
                        <IconButton
                          size="small"
                          aria-label={SCENARIOS_COPY.hideGroup}
                          onClick={() => onHideGroup(section.id)}
                          sx={{
                            p: 0.25,
                            color: "text.subtitle",
                            "&:hover": { color: "text.primary" },
                          }}
                        >
                          <Iconify icon="solar:eye-closed-linear" width={14} />
                        </IconButton>
                      </Tooltip>
                    )}
                  </Stack>
                </TableCell>
              </TableRow>
            )}

            {section.rows.map((row) => {
              // The scenario's stable place in the whole suite, minted server
              // side — not a per-page counter (it survives filters and paging).
              const idx = row.number;
              const p = row.persona;
              const subTasks = row.subTasks || [];
              const personaLine = personaSubline(p);
              const callActorLine = `With ${(row.callActors || []).map((one) => one.name).join(", ")}`;
              const briefText = row.situation || row.task || "";
              const passesWhenText = row.outcome || row.expected || "";

              return (
                <TableRow
                  key={row.id}
                  hover
                  onClick={onOpen ? () => onOpen(row) : undefined}
                  // Reachable from the keyboard too: Tab to the row, Enter opens it.
                  tabIndex={onOpen ? 0 : undefined}
                  onKeyDown={
                    onOpen
                      ? (e) => {
                          if (e.target !== e.currentTarget || e.key !== "Enter")
                            return;
                          e.preventDefault();
                          onOpen(row);
                        }
                      : undefined
                  }
                  aria-label={
                    onOpen
                      ? SCENARIOS_COPY.openRow(row.name || row.title)
                      : undefined
                  }
                  sx={{
                    height: limits.height,
                    ...(onOpen && {
                      cursor: "pointer",
                      "&:focus-visible": {
                        outline: "2px solid",
                        outlineColor: "primary.main",
                        outlineOffset: -2,
                      },
                    }),
                  }}
                >
                  {!locked && (
                    // Pinned to the left edge so the selection stays in reach
                    // while the table scrolls sideways.
                    <TableCell
                      padding="checkbox"
                      sx={pinnedSelectCellSx}
                      onClick={stopRowClick}
                    >
                      <Checkbox
                        size="small"
                        checked={!isUnsavedAddition(row) && rowChecked(row.id)}
                        {...unsavedCheckboxProps(row)}
                        onChange={() => toggle(row.id)}
                        sx={selectableCheckboxSx}
                      />
                    </TableCell>
                  )}
                  <TableCell
                    sx={{
                      ...pinnedBodyCellSx("left", pinnedLeft["#"]),
                      ...pinnedEdgeSx,
                      typography: "s1",
                      color: "text.subtitle",
                      fontVariantNumeric: "tabular-nums",
                      verticalAlign: "top",
                    }}
                  >
                    {idx}
                  </TableCell>

                  <TableCell
                    sx={{
                      overflow: "hidden",
                      verticalAlign: "top",
                    }}
                  >
                    <Stack direction="row" alignItems="center" spacing={0.75}>
                      <TruncTooltip title={row.name || row.title}>
                        <Typography
                          noWrap
                          sx={{
                            typography: "s1",
                            fontWeight: "fontWeightMedium",
                          }}
                        >
                          {row.name || row.title}
                        </Typography>
                      </TruncTooltip>
                      <SourceChip label={rowSourceLabel(row, batch)} />
                      {row.critical && (
                        <Tooltip arrow title={SCENARIOS_COPY.critical}>
                          <Box sx={{ display: "flex" }}>
                            <Iconify
                              icon="solar:danger-triangle-bold"
                              width={13}
                              sx={{ color: "status.danger.solid" }}
                            />
                          </Box>
                        </Tooltip>
                      )}
                      <UnsavedMark row={row} />
                      <LifecycleMark
                        lifecycle={row.lifecycle}
                        validating={Boolean(isValidating?.(row))}
                      />
                    </Stack>
                    <TruncTooltip title={row.summary || row.title}>
                      <Typography
                        noWrap
                        sx={{ typography: "s3", color: "text.subtitle" }}
                      >
                        {row.summary || row.title}
                      </Typography>
                    </TruncTooltip>
                    {row.callActors?.length > 0 && (
                      <TruncTooltip title={callActorLine}>
                        <Typography
                          noWrap
                          sx={{ typography: "s3", color: "text.secondary" }}
                        >
                          {callActorLine}
                        </Typography>
                      </TruncTooltip>
                    )}
                    {(row.surfaceTask || worldSurface) && (
                      <SurfaceTaskChips
                        surfaceTask={row.surfaceTask}
                        worldSurface={worldSurface}
                        compact
                      />
                    )}
                  </TableCell>

                  <TableCell sx={{ overflow: "hidden", verticalAlign: "top" }}>
                    <TruncTooltip title={p?.name || ""}>
                      <Typography noWrap sx={{ typography: "s1" }}>
                        {p?.name}
                      </Typography>
                    </TruncTooltip>
                    {personaLine && (
                      <Typography
                        noWrap
                        sx={{ typography: "s3", color: "text.subtitle" }}
                      >
                        {personaLine}
                      </Typography>
                    )}
                  </TableCell>

                  <TableCell
                    onClick={stopRowClick}
                    sx={{ overflow: "hidden", verticalAlign: "top" }}
                  >
                    {envId && (
                      <ScenarioTagCell
                        envId={envId}
                        scenarioKey={row.scenarioKey}
                        tags={row.tags}
                        locked={locked}
                        lockTooltip={lockTooltip}
                      />
                    )}
                  </TableCell>

                  <TableCell sx={{ overflow: "hidden", verticalAlign: "top" }}>
                    <SubTasksCell subTasks={subTasks} limit={limits.subTasks} />
                  </TableCell>

                  <TableCell sx={{ overflow: "hidden", verticalAlign: "top" }}>
                    <ClampCell text={briefText} lines={limits.lines} />
                  </TableCell>

                  <TableCell sx={{ overflow: "hidden", verticalAlign: "top" }}>
                    <ClampCell text={passesWhenText} lines={limits.lines} />
                  </TableCell>

                  <TableCell />

                  <TableCell
                    align="right"
                    onClick={stopRowClick}
                    sx={{
                      ...pinnedBodyCellSx("right"),
                      whiteSpace: "nowrap",
                      verticalAlign: "top",
                      width: 96,
                      minWidth: 96,
                    }}
                  >
                    <Tooltip
                      arrow
                      title={
                        editLocked ? lockTooltip : SCENARIOS_COPY.editLabel
                      }
                    >
                      <Box component="span" sx={{ display: "inline-flex" }}>
                        <IconButton
                          size="small"
                          disabled={editLocked}
                          aria-label={SCENARIOS_COPY.editNamed(
                            row.name || row.title,
                          )}
                          onClick={() => onEdit?.(row)}
                        >
                          <Iconify
                            icon="solar:pen-new-square-linear"
                            width={15}
                            sx={{ color: "text.subtitle" }}
                          />
                        </IconButton>
                      </Box>
                    </Tooltip>
                    <Tooltip
                      arrow
                      title={editLocked ? lockTooltip : removeTitle(row)}
                    >
                      <Box component="span" sx={{ display: "inline-flex" }}>
                        <IconButton
                          size="small"
                          disabled={editLocked || isArchived(row)}
                          aria-label={SCENARIOS_COPY.removeNamed(
                            row.name || row.title,
                          )}
                          onClick={() => onRemove(row.id)}
                        >
                          <Iconify
                            icon="solar:trash-bin-trash-linear"
                            width={15}
                            sx={{
                              color: isArchived(row)
                                ? "action.disabled"
                                : "text.subtitle",
                            }}
                          />
                        </IconButton>
                      </Box>
                    </Tooltip>
                  </TableCell>
                </TableRow>
              );
            })}
          </Fragment>
        ))}
      </TableBody>
    </Table>
  );
}

ScenarioTable.propTypes = {
  rows: PropTypes.arrayOf(SCENARIO_SHAPE).isRequired,
  groups: PropTypes.arrayOf(GROUP_SHAPE),
  onEdit: PropTypes.func,
  onRemove: PropTypes.func,
  // Opens a row in full (the scenario drawer).
  onOpen: PropTypes.func,
  onHideGroup: PropTypes.func,
  selectedIds: PropTypes.arrayOf(PropTypes.string),
  onSelectionChange: PropTypes.func,
  // Predicate selection model (useSelection). When present it drives the
  // checkboxes and supersedes selectedIds/onSelectionChange.
  selection: PropTypes.object,
  pageIds: PropTypes.arrayOf(PropTypes.string),
  onTogglePage: PropTypes.func,
  locked: PropTypes.bool,
  editLocked: PropTypes.bool,
  lockTooltip: PropTypes.string,
  envId: PropTypes.string,
  worldSurface: PropTypes.object,
  batch: BATCH_SHAPE,
  total: PropTypes.number,
  rowHeight: PropTypes.oneOf(Object.keys(ROW_HEIGHTS)),
  // (row) => whether a running validation is proving it.
  isValidating: PropTypes.func,
};
