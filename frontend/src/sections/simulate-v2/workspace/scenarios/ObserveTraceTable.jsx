import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useRef } from "react";
import { Box, Typography, useTheme } from "@mui/material";
import { AgGridReact } from "ag-grid-react";
import "src/styles/clean-data-table.css";
import { useAgThemeWith } from "src/hooks/use-ag-theme";
import CustomTraceRenderer from "src/sections/projects/LLMTracing/Renderers/CustomTraceRenderer";
import CustomTraceHeaderRenderer from "src/sections/projects/LLMTracing/Renderers/CustomTraceHeaderRenderer";
import { FAKE_CLOSE, FAKE_OPEN } from "../../_mock/rsiModel";
import { hashSeed } from "../../_mock/runStream";

/*
  From Observe's list, drawn as Observe draws it: the same grid, header icons,
  cells (status chip, latency, tokens and cost with their breakdowns) and
  column order — Trace Name, then what decides the pick (Result, Missing),
  then Input, Output, Timestamp, Status, Latency, Tokens, Total Cost, and
  Agent last. Nothing is pinned.
  Sessions and voice calls get the columns of Observe's sessions and calls
  lists. The one difference: a row expands in place to show what was said
  (we're already in a drawer, and only one is open at a time).
*/

/* A cell's text without the fake-value markers (the expanded row shows them). */
const plain = (t = "") =>
  String(t).replace(new RegExp(`${FAKE_OPEN}(.*?)${FAKE_CLOSE}`, "g"), "$1");

/* The lines this trace itself holds — earlier session turns are carried in. */
const ownTurns = (conv) => (conv.shown || []).slice(conv.priorTurns || 0);

const COLS = {
  turn: [
    ["trace_name", "Trace Name", { width: 140 }],
    ["input", "Input", { flex: 2, minWidth: 170 }],
    ["output", "Output", { flex: 2, minWidth: 170 }],
    ["start_time", "Timestamp", { width: 140 }],
    ["status", "Status", { width: 85 }],
    ["latency", "Latency", { width: 85 }],
    ["total_tokens", "Tokens", { width: 160 }],
    ["cost", "Total Cost", { width: 100 }],
  ],
  session: [
    ["session_id", "Session Id", { width: 130 }],
    ["first_message", "First Message", { flex: 2, minWidth: 200 }],
    ["last_message", "Last Message", { flex: 2, minWidth: 200 }],
    ["start_time", "Start Time", { width: 140 }],
    ["duration", "Duration", { width: 105 }],
    ["trace_count", "Traces", { width: 95 }],
  ],
  call: [
    ["call_id", "Call ID", { width: 95 }],
    ["input", "Input", { flex: 2, minWidth: 220 }],
    ["start_time", "Timestamp", { width: 140 }],
    ["status", "Status", { width: 90 }],
    ["duration", "Duration", { width: 105 }],
    ["turn_count", "Turn Count", { width: 110 }],
    ["ended_reason", "Ended Reason", { width: 170 }],
  ],
};
/* What an import needs, after Observe's own columns. */
const IMPORT_COLS = [
  ["result", "Result", { width: 92 }],
  ["missing", "Missing", { width: 115 }],
  ["agent", "Agent", { width: 88 }],
];

const fmtDur = (s) =>
  s == null ? "-" : s >= 60 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${s}s`;

/* One row as Observe's list returns it. Usage the sample traces don't carry
   is filled in deterministically from the trace id. */
const observeRowOf = (conv, kind, added) => {
  const h = Math.abs(hashSeed(String(conv.traceId || conv.id)));
  const prompt = 400 + (h % 900);
  const completion = 80 + (Math.floor(h / 8) % 260);
  const turns = ownTurns(conv);
  const firstCaller = turns.find((t) => t.role === "caller")?.text || "";
  const lastCaller =
    [...turns].reverse().find((t) => t.role === "caller")?.text || "";
  const lastAgent =
    [...turns].reverse().find((t) => t.role === "agent")?.text || "";
  const all = conv.shown || [];
  const missing = [
    !conv.evidence?.startingState && "Starting state",
    !conv.evidence?.tools && "tool calls",
  ].filter(Boolean);
  const failed = conv.outcome === "failed";
  return {
    id: conv.id,
    added,
    failed,
    trace_id: conv.traceId,
    trace_name: conv.topic || conv.traceId,
    input: plain(kind === "turn" ? lastCaller : firstCaller),
    output: plain(lastAgent) || "-",
    start_time: conv.at,
    status: conv.status || "OK",
    latency: conv.latencyS != null ? conv.latencyS * 1000 : null,
    prompt_tokens: prompt,
    completion_tokens: completion,
    total_tokens: prompt + completion,
    cost: +(prompt * 0.0000025 + completion * 0.00001).toFixed(5),
    session_id: conv.sessionId || conv.traceId,
    first_message: plain(all.find((t) => t.role === "caller")?.text || ""),
    last_message: plain(
      [...all].reverse().find((t) => t.role === "agent")?.text || "",
    ),
    duration: fmtDur(conv.durationS),
    trace_count: conv.traceIds?.length ?? 1,
    call_id: conv.traceId,
    turn_count: all.length,
    ended_reason: failed ? "Customer ended call" : "Assistant ended call",
    result:
      added === "added"
        ? "Added"
        : added === "drafted"
          ? "Drafted"
          : failed
            ? "Failed"
            : "Passed",
    missing: missing.length
      ? missing.join(", ").replace(/^./, (c) => c.toUpperCase())
      : "—",
    agent: conv.agentVersion || "—",
  };
};

/* Result, Missing — colour only where it says something. */
function ImportCell({ value, colDef, data }) {
  const id = colDef.field;
  const color =
    id === "result"
      ? data.added
        ? "text.disabled"
        : data.failed
          ? "status.danger.fg"
          : "text.secondary"
      : id === "missing" && value !== "—"
        ? "status.warning.fg"
        : value === "—"
          ? "text.disabled"
          : "text.secondary";
  return (
    <Box
      sx={{ px: 1.5, height: "100%", display: "flex", alignItems: "center" }}
    >
      <Typography noWrap sx={{ fontSize: 13, color }}>
        {value}
      </Typography>
    </Box>
  );
}
ImportCell.propTypes = {
  value: PropTypes.any,
  colDef: PropTypes.object,
  data: PropTypes.object,
};

export default function ObserveTraceTable({
  kind = "turn",
  convs,
  stateOf,
  picked,
  onPick,
  renderDetail,
}) {
  const theme = useTheme();
  const gridRef = useRef(null);
  const agTheme = useAgThemeWith(
    useMemo(
      () => ({
        columnBorder: false,
        headerColumnBorder: false,
        wrapperBorder: { width: 0 },
        wrapperBorderRadius: 0,
        rowBorder: { width: 1, color: theme.palette.border.subtle },
        /* 11px, like every table in this drawer (s2) — Observe's own page
           keeps its 13px. */
        fontSize: "11px",
        headerFontSize: "11px",
        headerFontWeight: 500,
        headerBackgroundColor: "transparent",
        headerTextColor: theme.palette.text.primary,
        rowHoverColor: theme.palette.action.hover,
      }),
      [theme],
    ),
  );

  const byId = useMemo(() => new Map(convs.map((c) => [c.id, c])), [convs]);
  const rowData = useMemo(
    () => convs.map((c) => observeRowOf(c, kind, stateOf(c))),
    [convs, kind, stateOf],
  );

  /* Nothing pinned — every column scrolls together. The name first, then
     what decides the pick (Result, Missing), then Observe's own columns,
     Agent last. */
  const columnDefs = useMemo(() => {
    const observe = (COLS[kind] || COLS.turn).map(([id, name, size]) => ({
      field: id,
      headerName: name,
      ...size,
      cellRenderer: CustomTraceRenderer,
      context: { sourceColumn: { id, name } },
    }));
    const mine = Object.fromEntries(
      IMPORT_COLS.map(([id, name, size]) => [
        id,
        { field: id, headerName: name, ...size, cellRenderer: ImportCell },
      ]),
    );
    return [
      observe[0],
      mine.result,
      mine.missing,
      ...observe.slice(1),
      mine.agent,
    ];
  }, [kind]);

  const defaultColDef = useMemo(
    () => ({
      resizable: true,
      sortable: false,
      suppressHeaderMenuButton: true,
      suppressHeaderFilterButton: true,
      suppressHeaderContextMenu: true,
      minWidth: 80,
      headerComponent: CustomTraceHeaderRenderer,
      cellStyle: {
        padding: 0,
        height: "100%",
        display: "flex",
        flexDirection: "column",
        justifyContent: "center",
      },
    }),
    [],
  );

  /* The grid's ticks follow the picker's own state (Select all, a resumed
     draft), and its ticks write back to it. */
  const syncing = useRef(false);
  useEffect(() => {
    const api = gridRef.current?.api;
    if (!api) return;
    syncing.current = true;
    api.forEachNode((n) => {
      const want = !!picked[n.data?.id];
      if (n.isSelected() !== want && n.selectable) n.setSelected(want);
    });
    syncing.current = false;
  }, [picked, rowData]);
  const onSelectionChanged = useCallback(
    (e) => {
      if (syncing.current) return;
      onPick(
        Object.fromEntries(e.api.getSelectedRows().map((r) => [r.id, true])),
      );
    },
    [onPick],
  );

  const Detail = useCallback(
    ({ data }) => (
      <Box sx={{ bgcolor: "background.neutral" }}>
        {renderDetail(byId.get(data.id))}
      </Box>
    ),
    [byId, renderDetail],
  );

  return (
    <Box
      className="clean-data-table"
      sx={{
        height: "100%",
        minHeight: 320,
        display: "flex",
        flexDirection: "column",
        /* Observe's renderers set 13px inline; in this drawer every table
           reads at 11px (s2), so they're brought down here — scoped to this
           table, Observe's Tracing page is untouched. */
        "& .ag-cell, & .ag-cell *, & .ag-header-cell span": {
          fontSize: "11px !important",
          lineHeight: "16px !important",
        },
        /* Observe's text cell centres its text by line height; with 11px
           text it's centred by flex instead. */
        "& .ag-cell .default-cell-text": { alignSelf: "center" },
        "& .ag-header-cell .iconify, & .ag-header-cell svg": {
          width: "14px !important",
          height: "14px !important",
        },
      }}
    >
      <AgGridReact
        ref={gridRef}
        style={{ flex: 1, minHeight: 0 }}
        className="clean-data-table"
        theme={agTheme}
        animateRows={false}
        headerHeight={30}
        rowHeight={32}
        rowData={rowData}
        getRowId={(p) => p.data.id}
        columnDefs={columnDefs}
        defaultColDef={defaultColDef}
        tooltipShowDelay={0}
        rowSelection={{
          mode: "multiRow",
          enableClickSelection: false,
          isRowSelectable: (n) => !n.data?.added,
        }}
        onSelectionChanged={onSelectionChanged}
        masterDetail
        isRowMaster={() => true}
        detailRowAutoHeight
        detailCellRenderer={Detail}
        onRowClicked={(e) => {
          if (e.event?.target?.closest?.(".ag-selection-checkbox")) return;
          e.node.setExpanded(!e.node.expanded);
        }}
        onFirstDataRendered={(e) =>
          e.api.forEachNode((n) => n.setSelected(!!picked[n.data?.id]))
        }
      />
    </Box>
  );
}

ObserveTraceTable.propTypes = {
  kind: PropTypes.oneOf(["turn", "session", "call"]),
  convs: PropTypes.array.isRequired,
  /* (conv) => "added" | "drafted" | null */
  stateOf: PropTypes.func.isRequired,
  picked: PropTypes.object.isRequired,
  onPick: PropTypes.func.isRequired,
  renderDetail: PropTypes.func.isRequired,
};
