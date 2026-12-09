import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import {
  Box,
  ButtonBase,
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
import { useDebounce } from "src/hooks/use-debounce";
import { MONO } from "../world/world.constants";
import { OVERVIEW_COPY, startingTable } from "./overview.constants";

const SEARCH_DEBOUNCE_MS = 300;
// Cells are monospace and capped at this many characters, so a longer value is
// exactly the one the ellipsis cuts. Wide glyphs (CJK, emoji) take two cells.
const CELL_CHARS = 40;
const WIDE = /[^\t\n -\u024f\u2000-\u206f]/;
// shortcut: every row renders inside a capped, scrolling box (dev tops out at a
// few hundred rows); virtualize if environments start seeding thousands.
const GRID_MAX_HEIGHT = 360;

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

function Cell({ column, value, onOpen }) {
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
  const fits =
    text.length <= (WIDE.test(text) ? CELL_CHARS / 2 : CELL_CHARS) &&
    !text.includes("\n");
  if (fits && !nested) return <Typography sx={sx}>{text}</Typography>;
  return (
    <ButtonBase
      onClick={(event) => onOpen(event.currentTarget, column, value)}
      aria-haspopup="dialog"
      sx={{
        ...sx,
        display: "block",
        textAlign: "left",
        borderRadius: 0.5,
        "&:hover": { color: "primary.main" },
      }}
    >
      {text}
    </ButtonBase>
  );
}

Cell.propTypes = {
  column: PropTypes.string.isRequired,
  value: PropTypes.any,
  onOpen: PropTypes.func.isRequired,
};

export default function StartingDataGrid({ collection, schemaColumns }) {
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const { rows, columns } = useMemo(
    () => startingTable(collection, schemaColumns),
    [collection, schemaColumns],
  );
  const haystacks = useMemo(
    () =>
      rows.map((row) =>
        columns
          .map((c) => cellText(row[c.name]))
          .join("\n")
          .toLowerCase(),
      ),
    [rows, columns],
  );
  const [search, setSearch] = useState("");
  const query = useDebounce(search, SEARCH_DEBOUNCE_MS).trim().toLowerCase();
  const shown = query
    ? rows.filter((_, i) => haystacks[i].includes(query))
    : rows;
  const [full, setFull] = useState(null);

  return (
    <Box sx={{ borderTop: "1px solid", borderColor: "divider" }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ px: 2.5, py: 1 }}
      >
        <FormSearchField
          placeholder={OVERVIEW_COPY.searchRows}
          searchQuery={search}
          onChange={(event) => setSearch(event.target.value)}
          inputProps={{ "aria-label": OVERVIEW_COPY.searchRows }}
          sx={{ flex: 1, maxWidth: 280 }}
        />
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {query
            ? OVERVIEW_COPY.rowMatch(shown.length, rows.length)
            : OVERVIEW_COPY.rowCount(rows.length)}
        </Typography>
      </Stack>
      <Box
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
          sx={{
            "& td, & th": { px: 2.5, py: 0.75, borderColor: "divider" },
            "& tbody tr:last-of-type td": { borderBottom: 0 },
          }}
        >
          <TableHead>
            <TableRow>
              {columns.map((c) => (
                <TableCell
                  key={c.name}
                  sx={{ bgcolor: "background.neutral", whiteSpace: "nowrap" }}
                >
                  <Typography
                    sx={{ typography: "s2", fontWeight: 500, fontFamily: MONO }}
                  >
                    {c.name}
                  </Typography>
                  {c.type && (
                    <Typography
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
            {shown.map((row, i) => (
              // Seeded rows carry no shared id column to key on.
              // eslint-disable-next-line react/no-array-index-key
              <TableRow key={i} hover>
                {columns.map((c) => (
                  <TableCell key={c.name}>
                    <Cell
                      column={c.name}
                      value={row[c.name]}
                      onOpen={(anchor, column, value) =>
                        setFull({ anchor, column, value })
                      }
                    />
                  </TableCell>
                ))}
              </TableRow>
            ))}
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
            {full ? fullText(full.value) : ""}
          </Typography>
        </Box>
      </Popover>
    </Box>
  );
}

StartingDataGrid.propTypes = {
  collection: PropTypes.oneOfType([PropTypes.array, PropTypes.object])
    .isRequired,
  schemaColumns: PropTypes.arrayOf(
    PropTypes.shape({ name: PropTypes.string, type: PropTypes.string }),
  ),
};
