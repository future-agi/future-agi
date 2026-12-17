import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import {
  Box,
  ButtonBase,
  IconButton,
  Popover,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
  useMediaQuery,
} from "@mui/material";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import { highlightMatches } from "src/components/VoiceDetailDrawerV2/highlightMatches";
import { useDebounce } from "src/hooks/use-debounce";
import { MONO } from "../world/world.constants";
import { OVERVIEW_COPY, startingTable } from "./overview.constants";

const SEARCH_DEBOUNCE_MS = 300;
// Cells are monospace and capped at this many characters, so a longer value is
// exactly the one the ellipsis cuts.
const CELL_CHARS = 40;
// CJK and fullwidth glyphs take two cells; emoji already count as two units.
const WIDE =
  /[\u1100-\u115f\u2e80-\ua4cf\uac00-\ud7a3\uf900-\ufaff\ufe30-\ufe4f\uff00-\uff60\uffe0-\uffe6]/g;
const displayWidth = (text) => text.length + (text.match(WIDE)?.length ?? 0);
const GRID_MAX_HEIGHT = 360;
const ROW_HEIGHT = 33;
// Cell padding on both sides, so a column fits its longest value.
const CELL_PAD = 40;

const cellText = (value) =>
  value == null
    ? ""
    : typeof value === "object"
      ? JSON.stringify(value)
      : String(value);

const fullText = (value) =>
  value && typeof value === "object"
    ? JSON.stringify(value, null, 2)
    : String(value);

// Keystrokes stay in here: only the debounced query reaches the parent, so the
// rows don't re-render on every key.
export function DebouncedSearch({ label, onQuery, onStep }) {
  const [search, setSearch] = useState("");
  const query = useDebounce(search, SEARCH_DEBOUNCE_MS).trim().toLowerCase();
  useEffect(() => onQuery(query), [query, onQuery]);
  return (
    <FormSearchField
      placeholder={label}
      searchQuery={search}
      onChange={(event) => setSearch(event.target.value)}
      inputProps={{ "aria-label": label }}
      sx={{ flex: 1, maxWidth: 280 }}
      onKeyDown={(event) => {
        if (event.key !== "Enter") return;
        event.preventDefault();
        onStep(event.shiftKey ? -1 : 1);
      }}
    />
  );
}

DebouncedSearch.propTypes = {
  label: PropTypes.string.isRequired,
  onQuery: PropTypes.func.isRequired,
  // Enter steps to the next match, Shift+Enter to the previous one.
  onStep: PropTypes.func.isRequired,
};

// "3 of 60 matches" with previous and next.
export function MatchStepper({ at, count, onStep }) {
  return (
    <Stack direction="row" alignItems="center" spacing={0.5}>
      <Typography
        aria-live="polite"
        sx={{
          typography: "s3",
          color: "text.tertiary",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {OVERVIEW_COPY.matchAt(at + 1, count)}
      </Typography>
      <IconButton
        size="small"
        aria-label={OVERVIEW_COPY.previousMatch}
        disabled={count < 2}
        onClick={() => onStep(-1)}
      >
        <Iconify icon="solar:alt-arrow-up-linear" width={16} />
      </IconButton>
      <IconButton
        size="small"
        aria-label={OVERVIEW_COPY.nextMatch}
        disabled={count < 2}
        onClick={() => onStep(1)}
      >
        <Iconify icon="solar:alt-arrow-down-linear" width={16} />
      </IconButton>
    </Stack>
  );
}

MatchStepper.propTypes = {
  at: PropTypes.number.isRequired,
  count: PropTypes.number.isRequired,
  onStep: PropTypes.func.isRequired,
};

function Cell({ column, value, query, onOpen }) {
  const text = cellText(value);
  const sx = {
    typography: "s2",
    fontFamily: MONO,
    maxWidth: `${CELL_CHARS}ch`,
    whiteSpace: "nowrap",
    overflow: "hidden",
    textOverflow: "ellipsis",
    color: value == null ? "text.tertiary" : "text.primary",
  };
  if (value == null) return <Typography sx={sx}>—</Typography>;
  const nested = typeof value === "object" && Object.keys(value).length > 0;
  const fits = displayWidth(text) <= CELL_CHARS && !text.includes("\n");
  const shown = highlightMatches(text, query);
  if (fits && !nested) return <Typography sx={sx}>{shown}</Typography>;
  return (
    <ButtonBase
      onClick={(event) => onOpen(event.currentTarget, column, value)}
      aria-haspopup="dialog"
      sx={{
        ...sx,
        display: "block",
        textAlign: "left",
        borderRadius: 0.5,
        "&:hover, &.Mui-focusVisible": { color: "primary.main" },
      }}
    >
      {shown}
    </ButtonBase>
  );
}

Cell.propTypes = {
  column: PropTypes.string.isRequired,
  value: PropTypes.any,
  query: PropTypes.string,
  onOpen: PropTypes.func.isRequired,
};

export default function StartingDataGrid({ name, collection, schemaColumns }) {
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const { rows, columns } = useMemo(
    () => startingTable(collection, schemaColumns),
    [collection, schemaColumns],
  );
  // Each row's text once: search reads it, and it sizes the columns. Fixed
  // widths keep columns still while rows scroll in and out of view.
  const { haystacks, widths } = useMemo(() => {
    const longest = columns.map((c) =>
      Math.max(c.name.length, c.type?.length || 0),
    );
    const texts = rows.map((row) =>
      columns
        .map((c, i) => {
          const text = cellText(row[c.name]);
          longest[i] = Math.max(longest[i], displayWidth(text));
          return text;
        })
        .join("\n")
        .toLowerCase(),
    );
    return {
      haystacks: texts,
      widths: longest.map((n) => Math.min(n, CELL_CHARS)),
    };
  }, [rows, columns]);
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  // A new query starts from its first match, in the same render.
  const onQuery = useCallback((next) => {
    setQuery(next);
    setActive(0);
  }, []);
  const shown = useMemo(
    () => (query ? rows.filter((_, i) => haystacks[i].includes(query)) : rows),
    [rows, haystacks, query],
  );
  // Every cell holding the query, row by row: what next and previous step through.
  const cells = useMemo(() => {
    const found = [];
    if (!query) return found;
    shown.forEach((row, r) =>
      columns.forEach((c, col) => {
        if (cellText(row[c.name]).toLowerCase().includes(query))
          found.push([r, col]);
      }),
    );
    return found;
  }, [shown, columns, query]);
  const step = (by) =>
    setActive((at) => (at + by + cells.length) % cells.length);
  const [activeRow, activeCol] = cells[active] ?? [];
  const [full, setFull] = useState(null);
  const box = useRef(null);
  const virtualizer = useVirtualizer({
    count: shown.length,
    getScrollElement: () => box.current,
    // The box's height before it is measured, so the first paint fills it.
    initialRect: { width: 0, height: GRID_MAX_HEIGHT },
    estimateSize: () => ROW_HEIGHT,
    overscan: 10,
  });
  // A new search starts at the top; stepping brings the current cell into
  // view, sideways too when it sits in a column off to the side.
  useEffect(() => {
    if (box.current) box.current.scrollTop = 0;
  }, [query]);
  useEffect(() => {
    if (activeRow === undefined) return undefined;
    virtualizer.scrollToIndex(activeRow, { align: "center" });
    const frame = requestAnimationFrame(() => {
      const scroller = box.current;
      const cell = scroller?.querySelector("td[data-active]");
      if (!cell) return;
      const left = cell.offsetLeft;
      if (
        left < scroller.scrollLeft ||
        left + cell.offsetWidth > scroller.scrollLeft + scroller.clientWidth
      )
        scroller.scrollLeft = Math.max(0, left - scroller.clientWidth / 3);
    });
    return () => cancelAnimationFrame(frame);
  }, [activeRow, activeCol, virtualizer]);
  const items = virtualizer.getVirtualItems();
  const padTop = items[0]?.start ?? 0;
  const padBottom = virtualizer.getTotalSize() - (items.at(-1)?.end ?? 0);
  const spacer = (height) => (
    <tr aria-hidden>
      <td colSpan={columns.length} style={{ height, padding: 0, border: 0 }} />
    </tr>
  );

  return (
    <Box sx={{ borderTop: "1px solid", borderColor: "divider" }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ px: 2.5, py: 1 }}
      >
        <DebouncedSearch
          label={OVERVIEW_COPY.searchRows}
          onQuery={onQuery}
          onStep={(by) => cells.length && step(by)}
        />
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {query
            ? OVERVIEW_COPY.rowMatch(shown.length, rows.length)
            : OVERVIEW_COPY.rowCount(rows.length)}
        </Typography>
        {cells.length > 0 && (
          <MatchStepper at={active} count={cells.length} onStep={step} />
        )}
      </Stack>
      <Box
        ref={box}
        sx={{
          maxHeight: GRID_MAX_HEIGHT,
          overflow: "auto",
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        <Table
          stickyHeader
          size="small"
          aria-label={name}
          // Widths differ per table: style, not sx, so they add no CSS rules.
          style={{
            width: `calc(${widths.reduce((a, w) => a + w, 0)}ch + ${CELL_PAD * widths.length}px)`,
          }}
          sx={{
            tableLayout: "fixed",
            minWidth: 1,
            "& td, & th": {
              px: 2.5,
              py: 0.75,
              borderColor: "divider",
              typography: "s2",
              fontFamily: MONO,
            },
            "& tbody tr:last-of-type td": { borderBottom: 0 },
            // Marks add no width, so a highlighted value still fits its column.
            "& mark": { px: 0 },
            "& td[data-active] mark": {
              bgcolor: "warning.main",
              color: "warning.contrastText",
            },
          }}
        >
          <TableHead>
            <TableRow>
              {columns.map((c, i) => (
                <TableCell
                  key={c.name}
                  sx={{
                    bgcolor: "background.neutral",
                    whiteSpace: "nowrap",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                  }}
                  style={{ width: `calc(${widths[i]}ch + ${CELL_PAD}px)` }}
                >
                  <Typography
                    noWrap
                    sx={{ typography: "s2", fontWeight: 500, fontFamily: MONO }}
                  >
                    {c.name}
                  </Typography>
                  {c.type && (
                    <Typography
                      noWrap
                      sx={{ typography: "s3", color: "text.tertiary" }}
                    >
                      {c.type}
                    </Typography>
                  )}
                </TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>
            {padTop > 0 && spacer(padTop)}
            {items.map((item) => (
              <TableRow
                key={item.key}
                hover
                data-index={item.index}
                ref={virtualizer.measureElement}
              >
                {columns.map((c, col) => (
                  <TableCell
                    key={c.name}
                    data-active={
                      (item.index === activeRow && col === activeCol) ||
                      undefined
                    }
                  >
                    <Cell
                      column={c.name}
                      value={shown[item.index][c.name]}
                      query={query}
                      onOpen={(anchor, column, value) =>
                        setFull({ anchor, column, value })
                      }
                    />
                  </TableCell>
                ))}
              </TableRow>
            ))}
            {padBottom > 0 && spacer(padBottom)}
          </TableBody>
        </Table>
        {!shown.length && (
          <Typography
            sx={{ typography: "s2", color: "text.tertiary", px: 2.5, py: 1.5 }}
          >
            {OVERVIEW_COPY.noRowsMatch}
          </Typography>
        )}
      </Box>
      <Popover
        open={Boolean(full?.anchor)}
        anchorEl={full?.anchor}
        // Keep the value while the popover fades out.
        onClose={() => setFull((was) => ({ ...was, anchor: null }))}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transitionDuration={reduceMotion ? 0 : "auto"}
      >
        <Box sx={{ maxWidth: 480, maxHeight: 360, overflow: "auto", p: 1.5 }}>
          <Typography
            sx={{
              typography: "s3",
              color: "text.tertiary",
              fontFamily: MONO,
              mb: 0.5,
            }}
          >
            {full?.column}
          </Typography>
          <Typography
            component="pre"
            sx={{
              typography: "s2",
              fontFamily: MONO,
              whiteSpace: "pre-wrap",
              overflowWrap: "anywhere",
              m: 0,
            }}
          >
            {full ? highlightMatches(fullText(full.value), query) : ""}
          </Typography>
        </Box>
      </Popover>
    </Box>
  );
}

StartingDataGrid.propTypes = {
  name: PropTypes.string.isRequired,
  collection: PropTypes.oneOfType([PropTypes.array, PropTypes.object])
    .isRequired,
  schemaColumns: PropTypes.arrayOf(
    PropTypes.shape({ name: PropTypes.string, type: PropTypes.string }),
  ),
};
