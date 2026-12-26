import { memo, type KeyboardEvent, type SyntheticEvent } from "react";
import {
  Box,
  Checkbox,
  Stack,
  TableCell,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";

import { TagChip } from "src/components/tag-picker";
import {
  RECENT_RUN_OUTCOME,
  type RecentRunSummary,
} from "src/api/simulate-environments/scenarioHistory";
import MustPassButton from "./MustPassButton";
import RecentRunsDots from "./RecentRunsDots";
import ScenarioRowMenu, { type ScenarioRowLike } from "./ScenarioRowMenu";
import {
  ClampCell,
  LifecycleMark,
  SourceChip,
  SubTasksCell,
  TruncTooltip,
  UnsavedMark,
} from "./ScenarioTableCells";
import SurfaceTaskChips from "./SurfaceTaskChips";
import { personaSubline } from "./personaLabels";
import { FIXED_WIDTHS } from "./scenarioColumnWidths";
import {
  leftPinnedEdgeSx,
  numberLeft,
  pinnedBodyCellSx,
  rightPinnedEdgeSx,
  selectableCheckboxSx,
} from "./scenarioTable.styles";
import {
  ROW_HEIGHTS,
  SCENARIOS_COPY,
  evidenceOriginHref,
  isArchived,
  unsavedCheckboxProps,
} from "./scenarios.constants";

interface NamedSuite {
  name: string;
  version?: number | string | null;
}

// A scenario as mapScenarioRow maps it, as far as a row reads it.
export interface ScenarioTableRowData extends ScenarioRowLike {
  number?: number | null;
  summary?: string;
  situation?: string;
  task?: string;
  outcome?: string;
  expected?: string;
  suite?: string | null;
  namedSuites?: NamedSuite[];
  tags?: string[];
  persona?: {
    name?: string;
    gender?: string;
    ageGroup?: string;
    role?: string;
  } | null;
  callActors?: { name?: string }[];
  subTasks?: (string | { id?: string; label?: string })[];
  surfaceTask?: object | null;
  evidenceOrigin?: object | null;
  recentRuns?: RecentRunSummary[];
}

export type RowHeight = keyof typeof ROW_HEIGHTS;

interface ScenarioTableRowProps {
  row: ScenarioTableRowData;
  rowHeight: RowHeight;
  // No checkbox column.
  locked: boolean;
  checked: boolean;
  onToggle: (id: string) => void;
  editLocked: boolean;
  lockTooltip: string;
  mustPassDisabled: boolean;
  sourceLabel: string | null;
  // A running validation is proving this row.
  validating: boolean;
  isBenchmark: boolean;
  envId?: string;
  worldSurface?: object | null;
  onOpen?: (row: ScenarioTableRowData) => void;
  onEdit?: (row: ScenarioRowLike) => void;
  onToggleMustPass?: (row: ScenarioRowLike) => void;
  onValidate?: (row: ScenarioRowLike) => void;
  onArchive?: (row: ScenarioRowLike) => void;
  onRemove?: (id: string) => void;
}

const stopRowClick = (event: SyntheticEvent) => event.stopPropagation();

const formatSuitesTooltip = (suites: NamedSuite[]) =>
  suites
    .map((suite) =>
      suite.version ? `${suite.name} (v${suite.version})` : suite.name,
    )
    .join("\n");

function NameCell({
  row,
  isShort,
  sourceLabel,
  validating,
  isBenchmark,
  envId,
  worldSurface,
}: Pick<
  ScenarioTableRowProps,
  | "row"
  | "sourceLabel"
  | "validating"
  | "isBenchmark"
  | "envId"
  | "worldSurface"
> & { isShort: boolean }) {
  const name = row.name || row.title;
  const summary = row.summary || row.title;
  const callActorLine = `With ${(row.callActors || []).map((one) => one.name).join(", ")}`;
  return (
    <>
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        columnGap={0.75}
        rowGap={0.25}
        sx={{ minWidth: 0, "& > :first-of-type": { maxWidth: "100%" } }}
      >
        <TruncTooltip title={name}>
          <Typography
            noWrap
            sx={{
              typography: "s1",
              fontWeight: "fontWeightRegular",
              color: "text.primary",
            }}
          >
            {name}
          </Typography>
        </TruncTooltip>
        <SourceChip
          label={sourceLabel}
          evidence={Boolean(row.evidenceOrigin)}
          href={evidenceOriginHref(row.evidenceOrigin, envId)}
        />
        <UnsavedMark row={row} />
        {!isBenchmark && (
          <LifecycleMark lifecycle={row.lifecycle} validating={validating} />
        )}
      </Stack>
      {Array.isArray(row.tags) && row.tags.length > 0 && (
        <Stack direction="row" flexWrap="wrap" gap={0.5} sx={{ mt: 0.5 }}>
          {row.tags.map((tag) => (
            <TagChip key={tag} tag={tag} />
          ))}
        </Stack>
      )}
      {!isShort && summary && (
        <TruncTooltip title={summary}>
          <Typography noWrap sx={{ typography: "s3", color: "text.subtitle" }}>
            {summary}
          </Typography>
        </TruncTooltip>
      )}
      {!!row.callActors?.length && (
        <TruncTooltip title={callActorLine}>
          <Typography noWrap sx={{ typography: "s3", color: "text.secondary" }}>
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
}

function ActorCell({ persona }: Pick<ScenarioTableRowData, "persona">) {
  if (!persona?.name)
    return (
      <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
        —
      </Typography>
    );
  return (
    <TruncTooltip
      title={[persona.name, personaSubline(persona)]
        .filter(Boolean)
        .join(" · ")}
    >
      <Typography noWrap sx={{ typography: "s3" }}>
        <Box component="span" sx={{ color: "text.primary" }}>
          {persona.name}
        </Box>
        {persona.ageGroup && (
          <Box component="span" sx={{ color: "text.subtitle" }}>
            {` · ${persona.ageGroup}`}
          </Box>
        )}
      </Typography>
    </TruncTooltip>
  );
}

function SuitesCell({
  suite,
  namedSuites = [],
}: Pick<ScenarioTableRowData, "suite" | "namedSuites">) {
  if (namedSuites.length > 0)
    return (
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
    );
  if (suite)
    return (
      <Typography noWrap sx={{ typography: "s3", color: "text.secondary" }}>
        {suite}
      </Typography>
    );
  return (
    <Typography sx={{ typography: "s3", color: "text.tertiary" }}>—</Typography>
  );
}

// One scenario's row. Memoised, so ticking a row or saving another one renders
// the rows it changes and not the whole page: every prop has to keep its
// identity between renders.
function ScenarioTableRow({
  row,
  rowHeight,
  locked,
  checked,
  onToggle,
  editLocked,
  lockTooltip,
  mustPassDisabled,
  sourceLabel,
  validating,
  isBenchmark,
  envId,
  worldSurface,
  onOpen,
  onEdit,
  onToggleMustPass,
  onValidate,
  onArchive,
  onRemove,
}: ScenarioTableRowProps) {
  const limits = ROW_HEIGHTS[rowHeight];
  const isShort = rowHeight === "Short";
  const verticalAlign = isShort ? "middle" : "top";
  const textCellSx = { overflow: "hidden", verticalAlign };
  const archived = isArchived(row);
  const name = row.name || row.title;
  const openOnEnter = (e: KeyboardEvent) => {
    if (e.target !== e.currentTarget || e.key !== "Enter") return;
    e.preventDefault();
    onOpen?.(row);
  };

  return (
    <TableRow
      className="scenario-data-row"
      hover
      onClick={onOpen ? () => onOpen(row) : undefined}
      tabIndex={onOpen ? 0 : undefined}
      onKeyDown={onOpen ? openOnEnter : undefined}
      aria-label={onOpen ? SCENARIOS_COPY.openRow(name) : undefined}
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
        ...(archived && { opacity: 0.65 }),
      }}
    >
      {!locked && (
        <TableCell
          padding="checkbox"
          sx={{ ...pinnedBodyCellSx, left: 0, pl: 1.5, verticalAlign }}
          onClick={stopRowClick}
        >
          <Checkbox
            size="small"
            checked={checked}
            {...unsavedCheckboxProps(row)}
            onChange={() => onToggle(row.id)}
            sx={selectableCheckboxSx}
          />
        </TableCell>
      )}

      <TableCell
        sx={{
          ...pinnedBodyCellSx,
          left: numberLeft(locked),
          ...leftPinnedEdgeSx,
          typography: "s3",
          color: "text.tertiary",
          fontVariantNumeric: "tabular-nums",
          verticalAlign,
        }}
      >
        {row.number}
      </TableCell>

      <TableCell sx={textCellSx}>
        <NameCell
          row={row}
          isShort={isShort}
          sourceLabel={sourceLabel}
          validating={validating}
          isBenchmark={isBenchmark}
          envId={envId}
          worldSurface={worldSurface}
        />
      </TableCell>

      <TableCell sx={textCellSx}>
        <ActorCell persona={row.persona} />
      </TableCell>

      <TableCell sx={textCellSx}>
        <SuitesCell suite={row.suite} namedSuites={row.namedSuites} />
      </TableCell>

      <TableCell align="right" sx={textCellSx}>
        <SubTasksCell subTasks={row.subTasks || []} compact />
      </TableCell>

      <TableCell
        align="center"
        onClick={stopRowClick}
        sx={{ verticalAlign, width: FIXED_WIDTHS["Must pass"] }}
      >
        <MustPassButton
          variant="pill"
          showLabel={false}
          active={Boolean(row.critical)}
          failing={Boolean(
            row.critical &&
              row.recentRuns?.[0]?.outcome === RECENT_RUN_OUTCOME.FAILED,
          )}
          scenarioName={name}
          disabled={
            editLocked || archived || mustPassDisabled || !onToggleMustPass
          }
          disabledReason={
            editLocked
              ? lockTooltip
              : archived
                ? SCENARIOS_COPY.mustPassArchived
                : undefined
          }
          onToggle={() => onToggleMustPass?.(row)}
        />
      </TableCell>

      <TableCell sx={{ verticalAlign, width: FIXED_WIDTHS["Recent runs"] }}>
        <RecentRunsDots recentRuns={row.recentRuns} />
      </TableCell>

      <TableCell sx={textCellSx}>
        <ClampCell
          text={row.situation || row.task || ""}
          lines={limits.lines}
        />
      </TableCell>

      <TableCell sx={textCellSx}>
        <ClampCell
          text={row.outcome || row.expected || ""}
          lines={limits.lines}
        />
      </TableCell>

      <TableCell />

      <TableCell
        align="right"
        onClick={stopRowClick}
        sx={{
          ...pinnedBodyCellSx,
          right: 0,
          ...rightPinnedEdgeSx,
          whiteSpace: "nowrap",
          verticalAlign,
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
          onValidate={onValidate}
          onArchive={onArchive}
          onRemove={onRemove}
        />
      </TableCell>
    </TableRow>
  );
}

export default memo(ScenarioTableRow);
