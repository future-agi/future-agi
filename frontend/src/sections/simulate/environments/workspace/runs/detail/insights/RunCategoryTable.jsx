import PropTypes from "prop-types";
import { Fragment, useMemo, useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { sortCategoryTree } from "src/sections/projects/Insights/insightsDistribution";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { sortNotable } from "src/sections/projects/Insights/insightsNotable";
import { NotableChip, Swatch } from "src/sections/projects/Insights/parts";
import { useReport } from "src/sections/projects/Insights/reportContext";
import { ROW_HEIGHT } from "src/theme/sizes";

/*
  Every category of a run report: swatch, category and its rule, share,
  trials, and what stands out. No outer frame; it scrolls sideways when
  narrow; headers keep the shared table style. Observe's table counts traces,
  sessions or users and has its own column set and picker; a run report
  counts trials in these five columns, over Observe's category tree, colours
  and notable differences.
*/
const cell = { typography: "s1", color: "text.secondary", py: 0, px: 1.5 };
const numeric = { ...cell, fontVariantNumeric: "tabular-nums" };
const STANDS_OUT_MAX = 2;

function RunCategoryRow({ category, color, nested, toggle, onOpen }) {
  const { count, share } = category.stats ?? {};
  const standsOut = sortNotable(category.notable ?? []).slice(
    0,
    STANDS_OUT_MAX,
  );
  return (
    <TableRow
      hover
      onClick={() => onOpen(category.id)}
      sx={{
        height: nested ? ROW_HEIGHT.default : ROW_HEIGHT.twoLine,
        cursor: "pointer",
      }}
    >
      <TableCell sx={{ ...cell, px: 0, textAlign: "center" }}>
        {toggle && (
          <IconButton
            size="small"
            aria-label={`${toggle.open ? "Hide" : "Show"} the parts of ${category.name}`}
            aria-expanded={toggle.open}
            onClick={(event) => {
              event.stopPropagation();
              toggle.onToggle();
            }}
          >
            <Iconify
              icon={
                toggle.open
                  ? "solar:alt-arrow-down-linear"
                  : "solar:alt-arrow-right-linear"
              }
              width={14}
            />
          </IconButton>
        )}
      </TableCell>
      <TableCell sx={{ ...cell, pl: nested ? 4 : 1.5 }}>
        {/* The name is the row's keyboard stop: Enter opens its trials. */}
        <ButtonBase
          onClick={(event) => {
            event.stopPropagation();
            onOpen(category.id);
          }}
          aria-label={`See the ${formatCount(count)} trials in ${category.name}`}
          sx={{
            width: "100%",
            justifyContent: "flex-start",
            gap: 1,
            textAlign: "left",
            borderRadius: "4px",
            "&.Mui-focusVisible": {
              outline: "2px solid",
              outlineColor: "border.focus",
            },
          }}
        >
          {!nested && <Swatch color={color} size={8} />}
          <Box sx={{ minWidth: 0 }}>
            <Typography
              noWrap
              title={category.name}
              sx={{
                typography: "s1",
                fontWeight: nested ? 400 : 500,
                color: "text.primary",
              }}
            >
              {category.name}
            </Typography>
            {!nested && category.description && (
              <Typography
                noWrap
                title={category.description}
                sx={{ typography: "s3", color: "text.tertiary" }}
              >
                {category.description}
              </Typography>
            )}
          </Box>
        </ButtonBase>
      </TableCell>
      <TableCell align="right" sx={numeric}>
        {formatPercent(share)}
      </TableCell>
      <TableCell align="right" sx={numeric}>
        {formatCount(count)}
      </TableCell>
      <TableCell sx={cell}>
        {standsOut.length ? (
          <Stack
            direction="row"
            spacing={0.5}
            sx={{ minWidth: 0, overflow: "hidden" }}
          >
            {standsOut.map((note, i) => (
              <NotableChip key={`${category.id}:${i}`} note={note} />
            ))}
          </Stack>
        ) : (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            —
          </Typography>
        )}
      </TableCell>
    </TableRow>
  );
}
RunCategoryRow.propTypes = {
  category: PropTypes.object.isRequired,
  color: PropTypes.string,
  nested: PropTypes.bool,
  // {open, onToggle} for a category with parts of its own.
  toggle: PropTypes.shape({ open: PropTypes.bool, onToggle: PropTypes.func }),
  onOpen: PropTypes.func.isRequired,
};

export default function RunCategoryTable({ onOpenCategory }) {
  const report = useReport();
  // Ids of the categories showing their parts.
  const [shown, setShown] = useState([]);
  const tops = useMemo(
    () => sortCategoryTree(report.tree, "count", "desc"),
    [report.tree],
  );
  const withParts = tops.filter((top) => top.expandable).map((top) => top.id);
  const everyShown =
    withParts.length > 0 && withParts.every((id) => shown.includes(id));
  const flip = (id) =>
    setShown((ids) =>
      ids.includes(id) ? ids.filter((one) => one !== id) : [...ids, id],
    );

  return (
    <Box component="section" aria-labelledby="run-report-categories">
      <Stack direction="row" alignItems="flex-end" spacing={2} sx={{ mb: 1 }}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography
            id="run-report-categories"
            component="h3"
            sx={{ typography: "m3", fontWeight: 500 }}
          >
            Categories {tops.length}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            Click a category to see its trials
          </Typography>
        </Box>
        {withParts.length > 0 && (
          <Button
            variant="outlined"
            size="small"
            color="inherit"
            onClick={() => setShown(everyShown ? [] : withParts)}
          >
            {everyShown ? "Collapse all" : "Expand all"}
          </Button>
        )}
      </Stack>
      <Box sx={{ width: "100%", overflowX: "auto" }}>
        <Table size="small" sx={{ tableLayout: "fixed", minWidth: 640 }}>
          <TableHead>
            <TableRow>
              <TableCell sx={{ width: 36, px: 0 }} />
              <TableCell>Category</TableCell>
              <TableCell align="right" sx={{ width: 96 }}>
                Share
              </TableCell>
              <TableCell align="right" sx={{ width: 80 }}>
                Trials
              </TableCell>
              <TableCell sx={{ width: "32%" }}>Stands out</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {tops.map((top) => {
              const open = shown.includes(top.id);
              const swatch = report.colorOf(top.id);
              return (
                <Fragment key={top.id}>
                  <RunCategoryRow
                    category={top}
                    color={swatch}
                    toggle={
                      top.expandable
                        ? { open, onToggle: () => flip(top.id) }
                        : null
                    }
                    onOpen={onOpenCategory}
                  />
                  {top.expandable &&
                    open &&
                    top.childRows.map((part) => (
                      <RunCategoryRow
                        key={part.id}
                        category={part}
                        color={swatch}
                        nested
                        onOpen={onOpenCategory}
                      />
                    ))}
                </Fragment>
              );
            })}
          </TableBody>
        </Table>
      </Box>
    </Box>
  );
}

RunCategoryTable.propTypes = {
  // Shows a category's trials (by its id).
  onOpenCategory: PropTypes.func.isRequired,
};
