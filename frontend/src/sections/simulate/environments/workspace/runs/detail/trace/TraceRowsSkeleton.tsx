import {
  Box,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
  tableCellClasses,
  tableHeadClasses,
  tableRowClasses,
} from "@mui/material";

import {
  GROUP_BAND_PX,
  TEXT_COL_WIDTH,
  TRACE_CELL_KEYS,
  TRACE_COLUMNS,
  TRACE_HEAD_WIDTH,
  bandCellSx,
  bodyCellSx,
  headCellSx,
  numCellSx,
  pinnedLeftSx,
} from "./traceTable.constants";
import type { ScoredColumn } from "./traceTable.types";

const skeletonBar = {
  bgcolor: "divider",
  "@media (prefers-reduced-motion: reduce)": {
    "&::after": { animation: "none" },
  },
};

// The real table's grid: separate borders, and the dividers the theme hides
// on a last row.
const skeletonTableSx = {
  minWidth: 1000,
  tableLayout: "auto",
  borderCollapse: "separate",
  borderSpacing: 0,
  [`& .${tableRowClasses.root}:last-of-type .${tableCellClasses.root}:not(:first-of-type)`]:
    { borderLeftColor: "divider" },
  [`& .${tableHeadClasses.root} .${tableCellClasses.root}`]: {
    borderBottomColor: "divider",
  },
};
const skeletonHeadSx = { ...headCellSx, top: GROUP_BAND_PX };
const checkboxColSx = { width: 44, minWidth: 44, px: 1, textAlign: "center" };
const HEAD_WIDTHS: Record<string, number> = TRACE_HEAD_WIDTH;
const TEXT_KEYS: Record<string, number> = {
  scenario: TEXT_COL_WIDTH.long,
  situation: TEXT_COL_WIDTH.long,
  subGoals: TEXT_COL_WIDTH.long,
  idealOutcome: TEXT_COL_WIDTH.long,
  conversationBranch: TEXT_COL_WIDTH.short,
};

// One line of text in `typography`, as a bar: it keeps that line's height.
function Bar({
  width,
  typography = "s2",
}: {
  width: number | string;
  typography?: string;
}) {
  return (
    <Typography component="div" sx={{ typography }}>
      <Skeleton
        variant="text"
        animation="wave"
        width={width}
        sx={skeletonBar}
      />
    </Typography>
  );
}

// The size of a small checkbox, whose box sits in a 24px square.
const CheckboxBar = () => (
  <Skeleton
    variant="rounded"
    animation="wave"
    width={16}
    height={16}
    sx={{ ...skeletonBar, m: "4px auto", borderRadius: "4px" }}
  />
);
const groupCellSx = { ...bodyCellSx, py: 1.25, px: 2, verticalAlign: "middle" };
const DESC_KEYS = new Set<string>([
  "callDetails",
  ...Object.keys(TEXT_KEYS),
  "persona",
]);

// A group row's cell: the chevron, label and counts first, a count under the
// other text columns, and a figure over its aggregation under the rest.
function GroupSkeletonCell({
  first,
  desc,
  width = 0,
}: {
  first?: boolean;
  desc?: boolean;
  width?: number;
}) {
  return (
    <TableCell sx={groupCellSx}>
      {first ? (
        <Stack direction="row" alignItems="center" spacing={1.25}>
          <Skeleton
            variant="rounded"
            animation="wave"
            width={13}
            height={13}
            sx={skeletonBar}
          />
          <Bar width={width} />
          <Bar typography="s3" width={160} />
        </Stack>
      ) : desc ? (
        <Bar typography="s3" width={64} />
      ) : (
        <Stack spacing={0.25}>
          <Bar width={28} />
          <Bar typography="s3" width={24} />
        </Stack>
      )}
    </TableCell>
  );
}

// One scenario row's cell for `columnKey`, laid out like TraceCell's.
function SkeletonCell({
  columnKey,
  width,
}: {
  columnKey: string;
  width: number;
}) {
  if (columnKey === "callDetails")
    return (
      <TableCell sx={{ ...bodyCellSx, pl: 5 }}>
        <Box sx={{ mb: 0.125 }}>
          <Bar width={width} />
        </Box>
        <Stack direction="row" alignItems="center" spacing={0.75}>
          <Bar width={44} />
          <Stack direction="row" spacing={0.375}>
            {[0, 1, 2].map((dot) => (
              <Skeleton
                key={dot}
                variant="circular"
                animation="wave"
                width={7}
                height={7}
                sx={skeletonBar}
              />
            ))}
          </Stack>
          <Bar typography="s3" width={110} />
        </Stack>
        <Stack spacing={0.5} sx={{ mt: 1 }}>
          <Bar typography="s3" width={56} />
          <Bar typography="s3" width={width - 20} />
          <Bar typography="s3" width={width - 50} />
        </Stack>
      </TableCell>
    );
  if (columnKey === "persona")
    return (
      <TableCell sx={bodyCellSx}>
        <Stack spacing={0.5} sx={{ minWidth: 210 }}>
          {[150, 90, 180].map((w) => (
            <Skeleton
              key={w}
              variant="rounded"
              animation="wave"
              sx={{ ...skeletonBar, py: 0.5 }}
            >
              <Typography sx={{ typography: "s3", width: w }}>
                &nbsp;
              </Typography>
            </Skeleton>
          ))}
        </Stack>
      </TableCell>
    );
  const textWidth = TEXT_KEYS[columnKey];
  if (textWidth)
    return (
      <TableCell
        sx={{
          ...bodyCellSx,
          width: textWidth,
          minWidth: textWidth,
          maxWidth: textWidth,
        }}
      >
        <Bar width="90%" />
        <Bar width="70%" />
      </TableCell>
    );
  return (
    <TableCell sx={numCellSx}>
      <Bar width={36} />
    </TableCell>
  );
}

interface TraceRowsSkeletonProps {
  columns: Set<string>;
  // The sub-goal and eval columns, each with the band `group` it sits under.
  scored: (ScoredColumn & { group: string })[];
  firstColumnLabel?: string;
  selectable: boolean;
  // "open" or "closed" while grouped, as the real table's groups are.
  groups?: "open" | "closed";
  evalMenus: boolean;
  isBenchmark?: boolean;
}

// While the list loads: the real head rows over scenario rows drawn as bars,
// in the columns the table shows.
export default function TraceRowsSkeleton({
  columns,
  scored,
  firstColumnLabel,
  selectable,
  groups,
  evalMenus,
  isBenchmark = false,
}: TraceRowsSkeletonProps) {
  const keys = TRACE_CELL_KEYS.filter((key) => columns.has(key));
  // The band's segments, as the real table groups its columns.
  const band = TRACE_COLUMNS.filter((c) => keys.includes(c.key)).reduce<
    { name: string; span: number }[]
  >((acc, c) => {
    const last = acc[acc.length - 1];
    if (last && last.name === c.group) last.span += 1;
    else acc.push({ name: c.group, span: 1 });
    return acc;
  }, []);
  scored.forEach((e) => {
    const last = band[band.length - 1];
    if (last && last.name === e.group) last.span += 1;
    else band.push({ name: e.group, span: 1 });
  });
  return (
    <Box
      aria-busy="true"
      aria-label={isBenchmark ? "Loading tasks" : "Loading scenarios"}
      sx={{ height: "100%", overflow: "hidden" }}
    >
      <Table size="small" aria-hidden sx={skeletonTableSx}>
        <TableHead>
          <TableRow>
            {selectable && (
              <TableCell sx={{ ...bandCellSx, ...pinnedLeftSx }} />
            )}
            {band.map((segment) => (
              <TableCell
                key={segment.name}
                colSpan={segment.span}
                sx={bandCellSx}
              >
                {segment.name}
              </TableCell>
            ))}
          </TableRow>
          <TableRow>
            {selectable && (
              <TableCell sx={{ ...skeletonHeadSx, ...checkboxColSx }}>
                <CheckboxBar />
              </TableCell>
            )}
            {keys.map((key) => (
              <TableCell
                key={key}
                sx={{ ...skeletonHeadSx, width: HEAD_WIDTHS[key] }}
              >
                {key === "callDetails"
                  ? firstColumnLabel
                  : TRACE_COLUMNS.find((c) => c.key === key)?.label}
              </TableCell>
            ))}
            {scored.map((e) => (
              <TableCell key={e.id} sx={{ ...skeletonHeadSx, width: 150 }}>
                <Stack direction="row" alignItems="center" spacing={0.5}>
                  <Typography
                    noWrap
                    sx={{ typography: "s2", fontWeight: "fontWeightMedium" }}
                  >
                    {e.name}
                  </Typography>
                  {/* The room the eval's ⋮ menu button takes. */}
                  {evalMenus && e.group === "Evaluations" && (
                    <Box sx={{ width: 24, flexShrink: 0 }} />
                  )}
                </Stack>
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>
          {[180, 230, 150, 210, 170, 200].map((width, i) =>
            // Grouped, a group row leads, and closed groups show only theirs.
            groups === "closed" || (groups === "open" && i === 0) ? (
              <TableRow key={width}>
                {selectable && (
                  <TableCell sx={{ ...groupCellSx, ...checkboxColSx }}>
                    <CheckboxBar />
                  </TableCell>
                )}
                {keys.map((key, k) => (
                  <GroupSkeletonCell
                    key={key}
                    first={k === 0}
                    desc={DESC_KEYS.has(key)}
                    width={width}
                  />
                ))}
                {scored.map((e) => (
                  <GroupSkeletonCell key={e.id} />
                ))}
              </TableRow>
            ) : (
              <TableRow key={width}>
                {selectable && (
                  <TableCell sx={{ ...bodyCellSx, ...checkboxColSx }}>
                    <CheckboxBar />
                  </TableCell>
                )}
                {keys.map((key) => (
                  <SkeletonCell key={key} columnKey={key} width={width} />
                ))}
                {scored.map((e) => (
                  <TableCell key={e.id} sx={numCellSx}>
                    <Bar width={48} />
                  </TableCell>
                ))}
              </TableRow>
            ),
          )}
        </TableBody>
      </Table>
    </Box>
  );
}
