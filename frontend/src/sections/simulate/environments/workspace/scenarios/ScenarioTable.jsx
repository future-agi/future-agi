import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import PropTypes from "prop-types";
import { TagChip } from "src/components/tag-picker";
import ScenarioBatchRow from "./ScenarioBatchRow";
import MustPassButton from "./MustPassButton";
import ScenarioRowMenu from "./ScenarioRowMenu";
import RecentRunsDots from "./RecentRunsDots";
import { Fragment, useEffect, useMemo, useState } from "react";
import { RECENT_RUN_OUTCOME } from "src/api/simulate-environments/scenarioHistory";
import { alpha } from "@mui/material/styles";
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
import StatusBadge from "src/components/status-badge/StatusBadge";
import DraggableColResizer from "src/components/draggable-col-resizer";
import { TABLE_HEADER_HEIGHT } from "src/theme/sizes";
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
  evidenceOriginHref,
  isArchived,
  isUnsavedAddition,
  rowSourceLabel,
  unsavedCheckboxProps,
} from "./scenarios.constants";
import { FIXED_WIDTHS, useScenarioColumnWidths } from "./scenarioColumnWidths";
import { personaSubline } from "./personaLabels";
import { BATCH_SHAPE, GROUP_SHAPE, SCENARIO_SHAPE } from "./scenarios.shapes";
import SurfaceTaskChips from "./SurfaceTaskChips";
import {
  HELD_OUT_SPLIT_NOTICE,
  getScenarioMedia,
  isHeldOutTestSplit,
} from "./scenarioMaterialization";

const LOCK_TOOLTIP = "Fork this environment to edit.";

const rightPinnedEdgeSx = {
  boxShadow: (theme) =>
    `-1px 0 0 ${theme.palette.divider}, -8px 0 10px -6px ${alpha(
      theme.palette.common.black,
      0.1,
    )}`,
};

const pinnedBodyCellSx = (side, offset = 0) => ({
  position: "sticky",
  [side]: offset,
  zIndex: 1,
  bgcolor: "background.paper",
  transition: "background-image 120ms ease",
  ".MuiTableRow-hover:hover &": {
    backgroundImage: (theme) =>
      `linear-gradient(${theme.palette.action.hover}, ${theme.palette.action.hover})`,
  },
  ...(side === "right" && rightPinnedEdgeSx),
});

const HEAD_OFFSET = TABLE_HEADER_HEIGHT.default;

const HEADER_TIPS = { Brief: SCENARIOS_COPY.briefTip };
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
    content: `""`,
    position: "absolute",
    top: 0,
    bottom: 0,
    right: 0,
    width: "2px",
    bgcolor: "transparent",
    transition: "background-color 120ms",
  },
  "&:hover": edgeLine("border.hover"),
  "&:active": edgeLine("border.active"),
};

const selectableCheckboxSx = { p: 0 };
const stopRowClick = (event) => event.stopPropagation();

function formatSuitesTooltip(suites) {
  return suites
    .map((suite) =>
      suite.version ? `${suite.name} (v${suite.version})` : suite.name,
    )
    .join("\n");
}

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
  const limits = ROW_HEIGHTS[rowHeight] || ROW_HEIGHTS.Short;
  const isShort = rowHeight === "Short";
  const cellVerticalAlign = isShort ? "middle" : "top";
  const localColumnWidths = useScenarioColumnWidths();
  const { widths, resizeHandlers, saveWidths } =
    columnWidths || localColumnWidths;

  const sections = useMemo(
    () =>
      groups?.length ? groups : [{ id: "all", label: null, rows: rows || [] }],
    [groups, rows],
  );

  const showLegacyBatchRow = Boolean(batch) && !hideBatchRow;
  const shownSections = showLegacyBatchRow && !batchOpen ? [] : sections;

  const allIds = useMemo(
    () =>
      sections.flatMap((s) => (s.rows || []).map((r) => r.id)).filter(Boolean),
    [sections],
  );

  const [internalSelected, setInternalSelected] = useState(() => new Set());
  const isControlled = Array.isArray(selectedIds);
  const selected = isControlled ? new Set(selectedIds) : internalSelected;

  const commit = (next) => {
    if (!isControlled) setInternalSelected(next);
    onSelectionChange?.(Array.from(next));
  };

  const model = selection || null;

  useEffect(() => {
    if (model || isControlled) return;
    setInternalSelected((prev) => {
      if (prev.size === 0) return prev;
      const present = new Set(allIds);
      const kept = new Set([...prev].filter((id) => present.has(id)));
      return kept.size === prev.size ? prev : kept;
    });
  }, [allIds, isControlled, model]);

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

  const columns = [
    ...(locked ? [] : ["select"]),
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
  const widthOf = (h) => widths[h] ?? FIXED_WIDTHS[h] ?? 0;
  const tableWidth = columns.reduce((sum, h) => sum + widthOf(h), 0);
  const numberLeft = locked ? 0 : FIXED_WIDTHS.select;
  const pinnedLeft = { "#": numberLeft };
  const pinnedEdgeSx = {
    boxShadow: (theme) => `1px 0 0 ${theme.palette.divider}`,
  };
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
        <TableHead>
          <TableRow
            sx={{
              "&:last-of-type .MuiTableCell-root": { borderColor: "divider" },
            }}
          >
            {columns.map((h, i) => {
              const isActions = i === columns.length - 1;
              const isSelect = h === "select";
              const isRightAligned = isActions || h === "Sub-goals";
              const isCenterAligned = h === "Must pass";
              const resize = resizeHandlers[h];
              const tip = HEADER_TIPS[h];
              const pinLeft = pinnedLeft[h];
              return (
                <TableCell
                  key={h || i}
                  align={
                    isCenterAligned
                      ? "center"
                      : isRightAligned
                        ? "right"
                        : "left"
                  }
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
                    position: "sticky",
                    top: 0,
                    zIndex: 3,
                    ...(h !== FILLER && { width: widthOf(h) }),
                    ...(pinLeft !== undefined && { left: pinLeft, zIndex: 4 }),
                    ...(h === "#" && pinnedEdgeSx),
                    ...(isSelect && {
                      "&.MuiTableCell-paddingCheckbox": {
                        width: FIXED_WIDTHS.select,
                      },
                      pl: 1.5,
                      left: 0,
                      zIndex: 4,
                    }),
                    ...(isActions && {
                      right: 0,
                      zIndex: 4,
                      width: FIXED_WIDTHS[""],
                      minWidth: FIXED_WIDTHS[""],
                      ...rightPinnedEdgeSx,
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
                        minWidth={72}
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
          {shownSections.map((section) => {
            const showBand = Boolean(section.label);
            const bandCount = section.totalInGroup ?? section.rows.length;
            return (
              <Fragment key={section.id}>
                {showBand && (
                  <TableRow className="group-band-row">
                    <TableCell
                      colSpan={columns.length}
                      sx={{
                        position: "sticky",
                        top: groupTopOffset,
                        zIndex: 2,
                        bgcolor: "background.paper",
                        borderBottom: "1px solid",
                        borderColor: "divider",
                        height: 32,
                        py: 0,
                        px: 1.5,
                      }}
                    >
                      <Stack
                        direction="row"
                        alignItems="center"
                        spacing={0.75}
                        sx={{
                          position: "sticky",
                          left: 12,
                          width: "max-content",
                          // The scroll box's visible width, so the hide button never lands past its edge.
                          maxWidth: "calc(100cqw - 24px)",
                        }}
                      >
                        <OverflowTooltip title={section.label}>
                          <Typography
                            noWrap
                            sx={{
                              typography: "s3",
                              fontWeight: "fontWeightMedium",
                              color: "text.primary",
                              minWidth: 0,
                            }}
                          >
                            {section.label}
                          </Typography>
                        </OverflowTooltip>
                        <Typography
                          sx={{
                            typography: "s3",
                            color: "text.tertiary",
                            fontVariantNumeric: "tabular-nums",
                          }}
                        >
                          {bandCount}
                        </Typography>
                        {onHideGroup && (
                          <Tooltip arrow title={SCENARIOS_COPY.hideGroup}>
                            <IconButton
                              size="small"
                              aria-label={SCENARIOS_COPY.hideGroup}
                              onClick={() => onHideGroup(section.id)}
                              sx={{
                                color: "text.subtitle",
                                opacity: 0,
                                transition: "opacity 120ms",
                                ".group-band-row:hover &": { opacity: 1 },
                                "&:focus-visible": { opacity: 1 },
                                "&:hover": { color: "text.primary" },
                              }}
                            >
                              <Iconify
                                icon="solar:eye-closed-linear"
                                width={13}
                              />
                            </IconButton>
                          </Tooltip>
                        )}
                      </Stack>
                    </TableCell>
                  </TableRow>
                )}

                {section.rows.map((row) => {
                  const idx = row.number;
                  const persona = row.persona;
                  const subTasks = row.subTasks || [];
                  const personaDetails = personaSubline(persona);
                  const actorFullTip = [persona?.name, personaDetails]
                    .filter(Boolean)
                    .join(" · ");
                  const callActorLine = `With ${(row.callActors || []).map((one) => one.name).join(", ")}`;
                  const briefText = row.situation || row.task || "";
                  const passesWhenText = row.outcome || row.expected || "";
                  const namedSuites = row.namedSuites || [];
                  const hasTags =
                    Array.isArray(row.tags) && row.tags.length > 0;
                  const media = getScenarioMedia(row);
                  const hasMediaPreview = Boolean(
                    media.url &&
                      (media.kind === "image" || media.kind === "audio"),
                  );
                  const isTestSplit = isHeldOutTestSplit(row);

                  const scenarioCellContent = (
                    <>
                      <Stack
                        direction="row"
                        alignItems="center"
                        flexWrap="wrap"
                        columnGap={0.75}
                        rowGap={0.25}
                        sx={{
                          minWidth: 0,
                          "& > :first-of-type": { maxWidth: "100%" },
                        }}
                      >
                        <TruncTooltip title={row.name || row.title}>
                          <Typography
                            noWrap
                            sx={{
                              typography: "s1",
                              fontWeight: "fontWeightRegular",
                              color: "text.primary",
                            }}
                          >
                            {row.name || row.title}
                          </Typography>
                        </TruncTooltip>
                        {isTestSplit && (
                          <Tooltip
                            arrow
                            describeChild
                            title={HELD_OUT_SPLIT_NOTICE}
                          >
                            <Box
                              component="span"
                              tabIndex={0}
                              data-testid="scenario-heldout-chip"
                              sx={{
                                display: "inline-flex",
                                flexShrink: 0,
                                borderRadius: "4px",
                                "&:focus-visible": {
                                  outline: "2px solid",
                                  outlineColor: "border.focus",
                                  outlineOffset: 1,
                                },
                              }}
                            >
                              <StatusBadge
                                status="held_out"
                                role="warning"
                                label="Held out"
                                size="sm"
                                dot={false}
                              />
                            </Box>
                          </Tooltip>
                        )}
                        <SourceChip
                          label={rowSourceLabel(row, batch)}
                          evidence={Boolean(row?.evidenceOrigin)}
                          href={evidenceOriginHref(
                            row?.evidenceOrigin,
                            envId,
                          )}
                        />
                        <UnsavedMark row={row} />
                        {!isBenchmark && (
                          <LifecycleMark
                            lifecycle={row.lifecycle}
                            validating={Boolean(isValidating?.(row))}
                          />
                        )}
                      </Stack>
                      {hasTags && (
                        <Stack
                          direction="row"
                          flexWrap="wrap"
                          gap={0.5}
                          sx={{ mt: 0.5 }}
                        >
                          {row.tags.map((tag) => (
                            <TagChip key={tag} tag={tag} />
                          ))}
                        </Stack>
                      )}
                      {!isShort && (row.summary || row.title) && (
                        <TruncTooltip title={row.summary || row.title}>
                          <Typography
                            noWrap
                            sx={{ typography: "s3", color: "text.subtitle" }}
                          >
                            {row.summary || row.title}
                          </Typography>
                        </TruncTooltip>
                      )}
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
                    </>
                  );

                  return (
                    <TableRow
                      key={row.id}
                      className="scenario-data-row"
                      hover
                      onClick={onOpen ? () => onOpen(row) : undefined}
                      tabIndex={onOpen ? 0 : undefined}
                      onKeyDown={
                        onOpen
                          ? (e) => {
                              if (
                                e.target !== e.currentTarget ||
                                e.key !== "Enter"
                              )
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
                        "& td": {
                          borderBottom: "1px solid",
                          borderColor: "divider",
                          py: isShort ? 1 : 1.25,
                        },
                        ...(onOpen && {
                          cursor: "pointer",
                          "&:focus-visible": {
                            outline: "2px solid",
                            outlineColor: "primary.main",
                            outlineOffset: "-2px",
                          },
                        }),
                        ...(isArchived(row) && { opacity: 0.65 }),
                      }}
                    >
                      {!locked && (
                        <TableCell
                          padding="checkbox"
                          sx={{
                            ...pinnedBodyCellSx("left"),
                            pl: 1.5,
                            verticalAlign: cellVerticalAlign,
                          }}
                          onClick={stopRowClick}
                        >
                          <Checkbox
                            size="small"
                            checked={
                              !isUnsavedAddition(row) && rowChecked(row.id)
                            }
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
                          typography: "s3",
                          color: "text.tertiary",
                          fontVariantNumeric: "tabular-nums",
                          verticalAlign: cellVerticalAlign,
                        }}
                      >
                        {idx}
                      </TableCell>

                      <TableCell
                        sx={{
                          overflow: "hidden",
                          verticalAlign: cellVerticalAlign,
                        }}
                      >
                        {hasMediaPreview ? (
                          <Stack
                            direction="row"
                            spacing={1}
                            alignItems="center"
                            sx={{ minWidth: 0 }}
                          >
                            {media.kind === "image" ? (
                              <Box
                                component="img"
                                src={media.url}
                                alt=""
                                data-testid="scenario-media-thumbnail"
                                sx={{
                                  width: 32,
                                  height: 32,
                                  borderRadius: "6px",
                                  objectFit: "cover",
                                  border: "1px solid",
                                  borderColor: "divider",
                                  bgcolor: "background.neutral",
                                  flexShrink: 0,
                                }}
                              />
                            ) : (
                              <Tooltip arrow title="Audio scenario">
                                <Box
                                  data-testid="scenario-media-audio-pill"
                                  aria-label="Audio scenario"
                                  sx={{
                                    display: "inline-flex",
                                    alignItems: "center",
                                    justifyContent: "center",
                                    width: 32,
                                    height: 24,
                                    borderRadius: "12px",
                                    border: "1px solid",
                                    borderColor: "divider",
                                    bgcolor: "action.hover",
                                    color: "text.secondary",
                                    flexShrink: 0,
                                  }}
                                >
                                  <Iconify
                                    icon="solar:volume-loud-linear"
                                    width={15}
                                  />
                                </Box>
                              </Tooltip>
                            )}
                            <Box sx={{ minWidth: 0, flex: 1 }}>
                              {scenarioCellContent}
                            </Box>
                          </Stack>
                        ) : (
                          scenarioCellContent
                        )}
                      </TableCell>

                      <TableCell
                        sx={{
                          overflow: "hidden",
                          verticalAlign: cellVerticalAlign,
                        }}
                      >
                        {persona?.name ? (
                          <TruncTooltip title={actorFullTip}>
                            <Typography noWrap sx={{ typography: "s3" }}>
                              <Box
                                component="span"
                                sx={{ color: "text.primary" }}
                              >
                                {persona.name}
                              </Box>
                              {persona.ageGroup && (
                                <Box
                                  component="span"
                                  sx={{ color: "text.subtitle" }}
                                >
                                  {` · ${persona.ageGroup}`}
                                </Box>
                              )}
                            </Typography>
                          </TruncTooltip>
                        ) : (
                          <Typography
                            sx={{ typography: "s3", color: "text.subtitle" }}
                          >
                            —
                          </Typography>
                        )}
                      </TableCell>

                      <TableCell
                        sx={{
                          overflow: "hidden",
                          verticalAlign: cellVerticalAlign,
                        }}
                      >
                        {namedSuites.length > 0 ? (
                          <Tooltip
                            arrow
                            title={
                              <Box sx={{ whiteSpace: "pre-line" }}>
                                {formatSuitesTooltip(namedSuites)}
                              </Box>
                            }
                          >
                            <Typography
                              noWrap
                              sx={{
                                typography: "s3",
                                color: "text.secondary",
                                fontVariantNumeric: "tabular-nums",
                              }}
                            >
                              {namedSuites.length === 1
                                ? "1 suite"
                                : `${namedSuites.length} suites`}
                            </Typography>
                          </Tooltip>
                        ) : row.suite ? (
                          <Typography
                            noWrap
                            sx={{ typography: "s3", color: "text.secondary" }}
                          >
                            {row.suite}
                          </Typography>
                        ) : (
                          <Typography
                            sx={{ typography: "s3", color: "text.tertiary" }}
                          >
                            —
                          </Typography>
                        )}
                      </TableCell>

                      <TableCell
                        align="right"
                        sx={{
                          overflow: "hidden",
                          verticalAlign: cellVerticalAlign,
                        }}
                      >
                        <SubTasksCell subTasks={subTasks} compact />
                      </TableCell>

                      <TableCell
                        align="center"
                        onClick={stopRowClick}
                        sx={{
                          verticalAlign: cellVerticalAlign,
                          width: FIXED_WIDTHS["Must pass"],
                        }}
                      >
                        <MustPassButton
                          variant="pill"
                          showLabel={false}
                          active={Boolean(row.critical)}
                          failing={Boolean(
                            row.critical &&
                              row.recentRuns?.[0]?.outcome ===
                                RECENT_RUN_OUTCOME.FAILED,
                          )}
                          scenarioName={row.name || row.title}
                          disabled={
                            editLocked ||
                            isArchived(row) ||
                            mustPassDisabled ||
                            !onToggleMustPass
                          }
                          disabledReason={
                            editLocked
                              ? lockTooltip
                              : isArchived(row)
                                ? SCENARIOS_COPY.mustPassArchived
                                : undefined
                          }
                          onToggle={() => onToggleMustPass?.(row)}
                        />
                      </TableCell>

                      <TableCell
                        sx={{
                          verticalAlign: cellVerticalAlign,
                          width: FIXED_WIDTHS["Recent runs"],
                        }}
                      >
                        <RecentRunsDots recentRuns={row.recentRuns} />
                      </TableCell>

                      <TableCell
                        sx={{
                          overflow: "hidden",
                          verticalAlign: cellVerticalAlign,
                        }}
                      >
                        <ClampCell text={briefText} lines={limits.lines} />
                      </TableCell>

                      <TableCell
                        sx={{
                          overflow: "hidden",
                          verticalAlign: cellVerticalAlign,
                        }}
                      >
                        {isTestSplit ? (
                          <Tooltip
                            arrow
                            describeChild
                            title={HELD_OUT_SPLIT_NOTICE}
                          >
                            <Box
                              component="span"
                              tabIndex={0}
                              data-testid="scenario-passes-when-heldout"
                              sx={{
                                display: "inline-block",
                                maxWidth: "100%",
                                overflow: "hidden",
                                textOverflow: "ellipsis",
                                whiteSpace: "nowrap",
                                typography: "s3",
                                color: "text.tertiary",
                                borderRadius: "2px",
                                "&:focus-visible": {
                                  outline: "2px solid",
                                  outlineColor: "border.focus",
                                  outlineOffset: 1,
                                },
                              }}
                            >
                              {SCENARIOS_COPY.passesWhenHeldOut}
                            </Box>
                          </Tooltip>
                        ) : (
                          <ClampCell
                            text={passesWhenText}
                            lines={limits.lines}
                          />
                        )}
                      </TableCell>

                      <TableCell />

                      <TableCell
                        align="right"
                        onClick={stopRowClick}
                        sx={{
                          ...pinnedBodyCellSx("right"),
                          whiteSpace: "nowrap",
                          verticalAlign: cellVerticalAlign,
                          width: FIXED_WIDTHS[""],
                          minWidth: FIXED_WIDTHS[""],
                        }}
                      >
                        <ScenarioRowMenu
                          row={row}
                          editLocked={editLocked}
                          lockTooltip={lockTooltip}
                          mustPassDisabled={mustPassDisabled}
                          onEdit={onEdit}
                          onToggleMustPass={onToggleMustPass}
                          onValidate={onValidateRow}
                          onArchive={onArchiveRow}
                          onRemove={onRemove}
                        />
                      </TableCell>
                    </TableRow>
                  );
                })}
              </Fragment>
            );
          })}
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
