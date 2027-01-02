/* eslint-disable react/prop-types */
import React from "react";
import { Box, Typography } from "@mui/material";
import { fmtCount, NUM_SX } from "src/sections/common/format/fmt";
import {
  BaselineCell,
  BestRunCell,
  DerivedDatasetsCell,
  ExperimentsCell,
  LastExperimentCell,
  NameCell,
  OwnerCell,
  RowMenu,
  SourceCell,
  TimeCell,
  UpdatedCell,
  VersionCell,
} from "./DatasetListCells";
import { BASELINE_HELP } from "./datasetList";
import DatasetStarToggle from "./organize/DatasetStarToggle";
import { DatasetDragHandle } from "./organize/FolderDnd";
import { realListColumnIds, datasetCaps } from "./realBackendCaps";

// Columns of the dataset list (PRODUCT-SPEC §3.1, SVP-4.1, DL#9–12). Every
// column is defined here; which show, in what order and frozen is the
// user's layout (`DATASET_LIST_COLUMNS` + useColumnLayout, A1-01/02).

const NumCell = ({ value }) => (
  <Typography typography="s2" sx={{ ...NUM_SX, width: "100%" }}>
    {fmtCount(value ?? 0)}
  </Typography>
);

// Drag handle: hidden at rest and non-interactive on hover-capable pointers
// so an invisible handle can never swallow clicks left of Name.
const dragHandleHoverSx = {
  opacity: 0,
  transition: "opacity 120ms",
  "@media (hover: hover)": { pointerEvents: "none" },
  ".MuiDataGrid-row:hover &, &:focus-within": {
    opacity: 1,
    pointerEvents: "auto",
  },
};
// Star toggle: subtly visible at rest (never an invisible click trap, and
// directly clickable without pre-hovering), full strength on hover/focus or
// when starred.
const starOpacitySx = (starred) => ({
  opacity: starred ? 1 : 0.35,
  transition: "opacity 120ms",
  ".MuiDataGrid-row:hover &, &:focus-within": { opacity: 1 },
});
// The grid focuses (and re-renders) the cell on mousedown, which would
// swallow the click (as RowMenu).
const stopMouseDown = (e) => e.stopPropagation();

// The drag handle's room at the start of the Name cell, in theme spacing
// units: its button (a 16 px icon with 2 px padding), pulled into the cell
// padding, then the gap before the name.
const HANDLE = 2.5;
const HANDLE_PULL = 0.75;
const NAME_GAP = 0.5;
const HANDLE_ROOM = HANDLE - HANDLE_PULL + NAME_GAP;
// When the star sits in a steady slot immediately left of the name text,
// offset the Name header so header and dataset titles share one left edge.
const STAR_ROOM = 2.5 + NAME_GAP;

/**
 * W9 A4, A6 (M4 mount): the Name cell with a drag handle (move to a folder;
 * editors only when folders exist) and the per-user star (anyone) sitting
 * predictably beside the name rather than stranded at the far right edge of
 * a wide Name cell.
 */
const NameWithOrg = ({ row, query, draggable, star = true, onOpen }) => (
  <Box
    sx={{
      display: "flex",
      alignItems: "flex-start",
      gap: NAME_GAP,
      width: "100%",
      minWidth: 0,
    }}
  >
    {draggable && (
      <Box
        onMouseDown={stopMouseDown}
        sx={{
          mt: 0.5,
          ml: -HANDLE_PULL,
          width: (t) => t.spacing(HANDLE),
          display: "flex",
          justifyContent: "center",
          flexShrink: 0,
          ...dragHandleHoverSx,
        }}
      >
        <DatasetDragHandle row={row} />
      </Box>
    )}
    {star && (
      <Box
        onMouseDown={stopMouseDown}
        sx={{
          mt: 0.5,
          flexShrink: 0,
          ...starOpacitySx(Boolean(row.starred)),
        }}
      >
        <DatasetStarToggle dataset={row} />
      </Box>
    )}
    <Box sx={{ flex: 1, minWidth: 0 }}>
      <NameCell row={row} query={query} onOpen={onOpen} />
    </Box>
  </Box>
);

/**
 * Every column def; the layout picks, orders and freezes them. `extra`
 * (the organisation columns) go before the ⋯ column, which stays last;
 * `draggable` (an editor, with the folder rail shown) adds the drag handle.
 * L1: on the real backend (`real`) the Name cell has no star (no star API
 * on dev), Rows counts the dataset's rows (no versions) and Experiments is
 * a plain count (the Experiments tab is not part of the Datasets launch).
 */
export function datasetListColumns({
  query,
  rowActions,
  canEdit,
  canDelete,
  draggable = false,
  starsAvailable = true,
  extra = [],
  real = datasetCaps().real,
}) {
  const caps = datasetCaps(real);
  const handle = draggable && caps.listFolders;
  const starShown = caps.listStars && starsAvailable;
  const headerRoom = (handle ? HANDLE_ROOM : 0) + (starShown ? STAR_ROOM : 0);
  const all = [
    {
      id: "name",
      accessorKey: "name",
      header: "Name",
      // Align the Name header with the start of the dataset name text.
      ...(headerRoom > 0 && {
        renderHeader: () => (
          <Box component="span" sx={{ pl: headerRoom }}>
            Name
          </Box>
        ),
      }),
      meta: { flex: 2 },
      // Leaves room for a vertical scrollbar at 1280 (no horizontal scroll).
      minSize: 248,
      cell: ({ row }) => (
        <NameWithOrg
          row={row.original}
          query={query}
          draggable={handle}
          star={starShown}
          onOpen={rowActions?.open}
        />
      ),
    },
    {
      id: "numberOfDatapoints",
      accessorKey: "numberOfDatapoints",
      header: "Rows",
      description: real ? "Rows in this dataset" : "Rows in the latest version",
      // Reserve the label, sort/menu icons and table padding in Firefox too.
      // Keep the existing semantic table typography and right alignment.
      size: 112,
      headerAlign: "right",
      align: "right",
      cell: ({ getValue }) => <NumCell value={getValue()} />,
    },
    {
      id: "version",
      header: "Version",
      size: 124,
      enableSorting: false,
      cell: ({ row }) => <VersionCell row={row.original} />,
    },
    {
      id: "lastExperiment",
      header: "Last experiment",
      size: 168,
      cell: ({ row }) => <LastExperimentCell row={row.original} />,
    },
    {
      id: "baseline",
      header: "Baseline",
      // IT-R4 G2 P9: the help is the header's tooltip (like Best), not a
      // second control in the header row (screen 01 budget).
      description: BASELINE_HELP,
      size: 120,
      cell: ({ row }) => <BaselineCell row={row.original} />,
    },
    {
      id: "bestRun",
      header: "Best",
      description:
        "Best run and its change vs the baseline (grey = within noise)",
      // IT-R4 finalize: room for `#1C · 91.7%  +25.0 pts n=24` (the score
      // was cut to `9…` at 172).
      size: 196,
      cell: ({ row }) => <BestRunCell row={row.original} />,
    },
    {
      id: "numberOfExperiments",
      accessorKey: "numberOfExperiments",
      header: "Experiments",
      size: 108,
      headerAlign: "right",
      align: "right",
      cell: ({ row, getValue }) =>
        real ? (
          <NumCell value={getValue()} />
        ) : (
          <Box sx={{ width: "100%", ...NUM_SX }}>
            <ExperimentsCell row={row.original} />
          </Box>
        ),
    },
    {
      id: "updatedAt",
      accessorKey: "updated_at",
      header: "Updated",
      size: 124,
      // Never changed since it was created (the two agree to the minute):
      // a dash rather than the same "just now" twice.
      cell: ({ row, getValue }) => (
        <UpdatedCell
          value={getValue()}
          created={row.original.createdAt}
          by={row.original.latest_version?.created_by_name}
        />
      ),
    },
    {
      id: "createdAt",
      accessorKey: "createdAt",
      header: "Created",
      description: "When the dataset was created. Click to change the order.",
      // L1: room for `Created` and its sort arrow (the default sort there).
      size: real ? 128 : 104,
      cell: ({ row, getValue }) => (
        <TimeCell value={getValue()} by={row.original.created_by_name} />
      ),
    },
    {
      id: "owner",
      header: "Owner",
      meta: { flex: 0.65 },
      minSize: 120,
      enableSorting: false,
      cell: ({ row }) => <OwnerCell row={row.original} />,
    },
    {
      id: "numberOfOptimisations",
      accessorKey: "numberOfOptimisations",
      header: "Optimizations",
      size: 112,
      enableSorting: false,
      headerAlign: "right",
      align: "right",
      cell: ({ getValue }) => <NumCell value={getValue()} />,
    },
    {
      id: "derivedDatasets",
      accessorKey: "derivedDatasets",
      header: "Derived",
      description:
        "Results of this dataset's experiments, one per variant. Click a count to open them.",
      size: 100,
      enableSorting: false,
      headerAlign: "right",
      align: "right",
      cell: ({ row }) => <DerivedDatasetsCell row={row.original} />,
    },
    {
      id: "source",
      accessorKey: "source",
      header: "Source",
      size: 104,
      enableSorting: false,
      cell: ({ getValue }) => <SourceCell value={getValue()} />,
    },
    ...extra,
    {
      id: "actions",
      header: "",
      size: 48,
      enableSorting: false,
      cell: ({ row }) => (
        <RowMenu
          row={row.original}
          actions={rowActions}
          canEdit={canEdit}
          canDelete={canDelete}
        />
      ),
    },
  ];
  // L1: the table shows every def it is given, whatever the layout's
  // catalog holds, so the real backend gets only the columns the active list
  // route answers (plus any caller-supplied organisation `extra` columns and
  // the ⋯ column).
  // shared-edit(F44): expose only the independently qualified metadata columns.
  const allowed = realListColumnIds();
  const extraIds = new Set((extra ?? []).map((c) => c.id));
  return real
    ? all.filter(
        (c) =>
          c.id === "actions" || allowed.includes(c.id) || extraIds.has(c.id),
      )
    : all;
}
