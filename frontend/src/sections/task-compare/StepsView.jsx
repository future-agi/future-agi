import React, {
  Fragment,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  IconButton,
  InputBase,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import KeyHintTooltip from "src/sections/common/ux/KeyHintTooltip";
import KeyCap from "src/sections/common/ux/KeyCap";
import { OutlineToggle } from "src/sections/common/ux/oneview";
import LanesGrid, { phoneLaneProps } from "./LanesGrid";
import { OneStep } from "./StepCell";
import { exactCall, gapLabel, shownStepRows } from "./stepModel";
import { gapId, lineId } from "./oneViewParams";

const PHONE_TARGET = { minHeight: 44, minWidth: 44 };

const CHANGE = {
  same: { glyph: "=", label: "Same as the baseline", color: "text.disabled" },
  input: { glyph: "~", label: "Input changed", color: "warning.main" },
  output: { glyph: "~", label: "Output changed", color: "warning.main" },
  error: { glyph: "~", label: "Error on one side", color: "error.main" },
  steps: { glyph: "~", label: "A step differs", color: "warning.main" },
  only: { glyph: "+", label: "Only here", color: "info.main" },
  missing: { glyph: "−", label: "Missing here", color: "text.secondary" },
};

/** Gutter change of lane `l` vs the baseline in one row. */
export function changeOf(row, l) {
  const base = row.cells[0];
  const cell = row.cells[l];
  if (row.kind === "gap") {
    if (cell) return "only";
    if (base) return "missing";
    return null;
  }
  if (!base && !cell) return null;
  if (base && !cell) return "missing";
  if (!base && cell) return "only";
  if (cell.inputChanged) return "input";
  if (cell.errorChanged) return "error";
  if (cell.outputChanged) return "output";
  if (cell.stepsChanged) return "steps";
  return "same";
}

const hatch = (t) =>
  `repeating-linear-gradient(135deg, ${t.palette.action.hover} 0 6px, transparent 6px 12px)`;

// `pageProps` tie the gutter to the phone lane page it sits on, so a hidden
// lane's gutter does not hold its row open either.
function Gutter({ change, pageProps }) {
  if (!change) return <Box {...pageProps} />;
  const c = CHANGE[change];
  return (
    <CustomTooltip describeChild show size="small" title={c.label}>
      <Box
        {...pageProps}
        sx={{ display: "flex", justifyContent: "center", pt: 0.75 }}
      >
        <Box
          component="span"
          aria-label={c.label}
          sx={{
            width: 18,
            height: 18,
            borderRadius: "50%",
            display: "grid",
            placeItems: "center",
            typography: "s2",
            fontWeight: 600,
            color: c.color,
            bgcolor: change === "same" ? "transparent" : "action.hover",
          }}
        >
          {c.glyph}
        </Box>
      </Box>
    </CustomTooltip>
  );
}
Gutter.propTypes = { change: PropTypes.string, pageProps: PropTypes.object };

// Center a row on the Steps scrollport's Y axis, leaving the current page
// and the outer Runs region alone even if the row spans several lanes.
export function scrollStepWithin(scroller, row) {
  if (!scroller || !row || !scroller.contains(row)) return;
  const { top, height } = row.getBoundingClientRect();
  scroller.scrollTop +=
    top -
    scroller.getBoundingClientRect().top +
    (height - scroller.clientHeight) / 2;
}

/**
 * The steps, one view (ONE-VIEW-SPEC §7.1 item 4 + §7.2): one toolbar
 * (`Differences only` · `Find in steps` · `4 differences ↑ ↓` · `Expand
 * all` · spacer · `Map` / `First wrong step ↵` when the map is collapsed ·
 * `View ▾`), then aligned rows: one plain line per step that opens in
 * place to its exact call, gutters `= ~ + −` per non-baseline lane, gap
 * rows with an outline `+`, the first wrong step with its red rule.
 */
export default function StepsView({
  built,
  lanes,
  header,
  view,
  setView,
  diffOnly,
  outline,
  onAcross,
  anchor,
  firstDifferenceRowId,
  query,
  onQuery,
  searchRef,
  shownRows,
  diffNav,
  scoreDifference = false,
  comparisonIncomplete = false,
  toolbarStart,
  toolbarEnd,
  toolbarBelow,
  toolbarMarker,
  fwNote,
  checkName,
  promptOf,
  onOpenTrace,
  onOpenSpan,
  onFixStep,
  canFixStep,
  phone = false,
  fit = false,
  pagerRef,
  onActiveLane,
  canOpenSpan,
}) {
  const n = lanes.length;
  const searchId = useId();
  const scroller = useRef(null);
  const [searchFocus, setSearchFocus] = useState(false);
  // The rows on screen: the caller's (the same rows its match count
  // reads), else filtered here the same way.
  const rows = useMemo(
    () => shownRows ?? shownStepRows(built, { diffOnly, query }),
    [shownRows, built, diffOnly, query],
  );
  const maxMs = useMemo(
    () =>
      Math.max(
        1,
        ...lanes.flatMap((l) => (l.steps ?? []).map((s) => s.ms ?? 0)),
      ),
    [lanes],
  );
  useEffect(() => {
    if (!anchor) return;
    const row = document.getElementById(`tc-row-${anchor}`);
    if (phone) scrollStepWithin(scroller.current, row);
    else row?.scrollIntoView({ block: "center", behavior: "smooth" });
  }, [anchor, phone]);

  const lineProps = (row, l, ln) => {
    const base =
      l > 0 && row.cells?.[0]?.type === "step" && ln.milestone
        ? row.cells[0].step
        : null;
    const id = lineId(row.id, lanes[l].id, ln.n);
    return {
      line: ln,
      open: outline.isOpen(id),
      onToggle: () => outline.toggle(id),
      onAcross: () => onAcross(row, l, ln.n),
      wrap: view.wrap,
      note: ln.firstWrong ? fwNote : null,
      checkName,
      base,
      isBase: l === 0,
      maxMs,
      color: lanes[l].color?.solid,
      prompt: promptOf(l, ln.n),
      showPrompts: view.prompts,
      model: lanes[l].modelOf?.(ln.n) ?? null,
      onOpenTrace: lanes[l].trial?.trace_id ? () => onOpenTrace(l) : null,
      onOpenSpan:
        onOpenSpan &&
        lanes[l].trial?.trace_id &&
        (!phone || canOpenSpan?.(l, ln.n))
          ? (event) => onOpenSpan(l, ln.n, event.currentTarget)
          : null,
      phone,
      onFixStep:
        ln.firstWrong && onFixStep && (!canFixStep || canFixStep(l))
          ? () => onFixStep(l, ln)
          : null,
    };
  };

  const diffText = scoreDifference
    ? "Scores differ"
    : comparisonIncomplete
      ? "Trace unavailable"
      : diffNav.total
        ? diffNav.index
          ? `Difference ${diffNav.index} of ${diffNav.total}`
          : `${diffNav.total} ${diffNav.total === 1 ? "difference" : "differences"}`
        : "No differences";
  const diffButton = (dir) => {
    const next = dir > 0;
    const label = next ? "Next difference" : "Previous difference";
    return (
      <CustomTooltip describeChild show size="small" title={label}>
        <IconButton
          aria-label={label}
          onClick={next ? diffNav.next : diffNav.prev}
          sx={PHONE_TARGET}
        >
          <Iconify
            icon={
              next ? "solar:alt-arrow-down-linear" : "solar:alt-arrow-up-linear"
            }
            width={18}
          />
        </IconButton>
      </CustomTooltip>
    );
  };
  const toolbar = phone ? (
    <Stack
      data-testid="tc-toolbar"
      gap={1}
      sx={{
        px: 1.5,
        py: 1,
        minWidth: 0,
        flexShrink: 0,
        borderBottom: "1px solid",
        borderColor: "divider",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        gap={1}
        sx={{
          "& .MuiToggleButtonGroup-root": {
            maxWidth: "100%",
            flexWrap: "wrap",
            gap: 1,
          },
          "& .MuiToggleButton-root.MuiToggleButtonGroup-grouped": {
            m: 0,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
          },
          "& button": { minWidth: 44, minHeight: 44, flexShrink: 0 },
        }}
      >
        {toolbarStart}
        {toolbarEnd}
      </Stack>
      <Stack gap={0.5} sx={{ minWidth: 0 }}>
        <Typography component="label" htmlFor={searchId} typography="s2">
          Find in steps
        </Typography>
        <InputBase
          id={searchId}
          inputRef={searchRef}
          fullWidth
          value={query}
          onChange={(e) => onQuery(e.target.value)}
          onKeyDown={(e) => {
            if (e.key !== "Escape") return;
            e.stopPropagation();
            onQuery("");
            e.target.blur();
          }}
          startAdornment={
            <Iconify
              icon="solar:magnifer-linear"
              width={16}
              sx={{ flexShrink: 0, mr: 0.75 }}
            />
          }
          sx={{
            boxSizing: "border-box",
            height: 44,
            minWidth: 0,
            px: 1,
            typography: "s1",
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            "&:focus-within": { borderColor: "primary.main" },
            "& input": { height: "100%", boxSizing: "border-box" },
          }}
        />
      </Stack>
      <Stack direction="row" flexWrap="wrap" alignItems="center" gap={1}>
        <Typography typography="s2" color="text.secondary" sx={{ mr: "auto" }}>
          {diffText}
        </Typography>
        {diffNav.total ? (
          <>
            {diffButton(-1)}
            {diffButton(1)}
          </>
        ) : null}
      </Stack>
      {toolbarMarker}
    </Stack>
  ) : (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      data-testid="tc-toolbar"
      sx={{
        px: 1.5,
        height: 34,
        flexShrink: 0,
        borderBottom: "1px solid",
        borderColor: "divider",
        minWidth: 0,
        overflow: "hidden",
      }}
    >
      {toolbarStart}
      {/* IT-R4 G4 P5: Differences only, Expand all and Map live in the View
          menu (TcViewMenu); keys D-free: the shortcuts still work. */}
      <KeyHintTooltip title="Find in steps" action="search">
        <Stack
          direction="row"
          alignItems="center"
          sx={{
            border: "1px solid",
            borderColor: searchFocus ? "primary.main" : "divider",
            borderRadius: 1,
            px: 0.75,
            height: 26,
            width: searchFocus || query ? 240 : 160,
            transition: "width 120ms",
            flexShrink: 1,
            minWidth: 110,
          }}
        >
          <Iconify
            icon="solar:magnifier-linear"
            width={14}
            sx={{ color: "text.disabled", flexShrink: 0 }}
          />
          <InputBase
            inputRef={searchRef}
            value={query}
            onChange={(e) => onQuery(e.target.value)}
            onFocus={() => setSearchFocus(true)}
            onBlur={() => setSearchFocus(false)}
            onKeyDown={(e) =>
              e.key === "Escape" &&
              (e.stopPropagation(), onQuery(""), e.currentTarget.blur())
            }
            placeholder="Find in steps"
            inputProps={{ "aria-label": "Find in steps" }}
            sx={{ ml: 0.5, typography: "s3", flex: 1, minWidth: 0 }}
          />
          {!query && !searchFocus ? <KeyCap>/</KeyCap> : null}
        </Stack>
      </KeyHintTooltip>
      <KeyHintTooltip
        title={
          diffNav.total
            ? "Next difference (Shift+click: previous)"
            : "The runs did the same here"
        }
        action="nextDiff"
      >
        <span>
          <Button
            size="small"
            color="inherit"
            disabled={!diffNav.total}
            onClick={(e) => (e.shiftKey ? diffNav.prev() : diffNav.next())}
            endIcon={
              diffNav.total ? (
                <Iconify icon="solar:alt-arrow-down-linear" width={16} />
              ) : null
            }
            sx={{
              typography: "s2",
              color: "text.secondary",
              minWidth: 0,
              flexShrink: 0,
              fontVariantNumeric: "tabular-nums",
              whiteSpace: "nowrap",
            }}
          >
            {diffText}
          </Button>
        </span>
      </KeyHintTooltip>
      <Box sx={{ flex: 1 }} />
      {toolbarMarker}
      {toolbarEnd}
    </Stack>
  );

  const renderCell = (b, l, active) => {
    const { row } = b;
    const { cell, lines } = b.cells[l];
    const lane = lanes[l];
    if (row.kind === "gap") {
      if (!cell)
        return (
          <Box
            {...phoneLaneProps(l, active)}
            sx={{ borderTop: "1px solid", borderColor: "divider" }}
          />
        );
      const gid = gapId(row.id, lane.id);
      const open = outline.isOpen(gid);
      return (
        <Box
          {...phoneLaneProps(l, active)}
          sx={{
            borderTop: "1px solid",
            borderColor: "divider",
            background: open ? undefined : hatch,
            px: 1.25,
            py: 0.5,
            minWidth: 0,
          }}
        >
          <Stack direction="row" alignItems="center" spacing={0.75}>
            <Box
              sx={
                phone
                  ? { "& button": { minWidth: 44, minHeight: 44 } }
                  : { display: "contents" }
              }
            >
              <OutlineToggle
                open={open}
                onToggle={() => outline.toggle(gid)}
                label={`the ${cell.count} ${cell.count === 1 ? "step" : "steps"} only in ${lane.label}`}
              />
            </Box>
            <Typography
              typography="s2"
              color="text.secondary"
              onClick={() => outline.toggle(gid)}
              sx={{
                cursor: "pointer",
                minWidth: 0,
                ...(phone && { overflowWrap: "anywhere" }),
              }}
            >
              {gapLabel(cell, lane.label)}
            </Typography>
          </Stack>
          {open ? (
            <Stack spacing={0.25} sx={{ mt: 0.5 }}>
              {lines.map((ln) => (
                <OneStep key={ln.n} {...lineProps(row, l, ln)} />
              ))}
            </Stack>
          ) : null}
        </Box>
      );
    }
    const peerOpen =
      !lines.some((ln) => outline.isOpen(lineId(row.id, lane.id, ln.n))) &&
      b.cells.some((c, o) =>
        c.lines.some((ln) => outline.isOpen(lineId(row.id, lanes[o].id, ln.n))),
      );
    return (
      <Box
        {...phoneLaneProps(l, active)}
        sx={{
          borderTop: "1px solid",
          borderColor: "divider",
          px: 1.25,
          py: 0.375,
          minWidth: 0,
          bgcolor: peerOpen ? "action.hover" : "transparent",
        }}
      >
        {lines.length ? (
          <Stack spacing={0.125}>
            {lines.map((ln) => (
              <OneStep key={ln.n} {...lineProps(row, l, ln)} />
            ))}
          </Stack>
        ) : (
          <Typography
            typography="s3"
            color="text.disabled"
            sx={{
              pt: 0.5,
              pl: "26px",
              ...(phone && { overflowWrap: "anywhere" }),
            }}
          >
            {lane.noTrace ? "" : `Not in ${lane.label}`}
          </Typography>
        )}
      </Box>
    );
  };

  const aligned = view.align !== "none";
  const empty = (template, active) => (
    <Box
      sx={
        phone ? { display: "grid", gridTemplateColumns: template } : undefined
      }
    >
      <Box
        sx={{
          p: phone ? 1.5 : 3,
          minWidth: 0,
          gridColumn: phone ? 1 + (aligned ? active * 2 : active) : undefined,
          overflowWrap: phone ? "anywhere" : undefined,
        }}
      >
        <Typography
          typography="s1"
          sx={phone ? { overflowWrap: "anywhere", minWidth: 0 } : undefined}
        >
          {query
            ? `No steps match "${query}".`
            : diffOnly
              ? "These runs took the same steps."
              : "No steps were recorded for these runs on this task."}
        </Typography>
        {query || diffOnly ? (
          <Button
            size="small"
            sx={{ mt: 1, ...(phone && PHONE_TARGET) }}
            onClick={() => (query ? onQuery("") : setView({ diff: false }))}
          >
            {query ? "Clear search" : "Show every step"}
          </Button>
        ) : null}
      </Box>
    </Box>
  );
  const unalignedLines = (i) => {
    const lines = built?.rows?.[0]?.cells?.[i]?.lines ?? [];
    const needle = query.trim().toLowerCase();
    return phone && needle
      ? lines.filter((ln) =>
          `${ln.text} ${exactCall(ln.step)}`.toLowerCase().includes(needle),
        )
      : lines;
  };
  return (
    <LanesGrid
      ref={scroller}
      laneCount={n}
      gutters={aligned}
      header={header}
      toolbar={
        <>
          {toolbar}
          {toolbarBelow}
        </>
      }
      phone={phone}
      fit={fit}
      laneIds={lanes.map((lane) => lane.id)}
      onActiveLane={onActiveLane}
      pagerRef={pagerRef}
    >
      {({ active, template }) =>
        aligned ? (
          <>
            {!rows.length ? empty(template, active) : null}
            {rows.map((b) => {
              const { row } = b;
              const isAnchor = anchor === row.id;
              const isFD = firstDifferenceRowId === row.id;
              return (
                <Box
                  key={row.id}
                  id={`tc-row-${row.id}`}
                  data-oneview-row
                  sx={{
                    display: "grid",
                    gridTemplateColumns: template,
                    bgcolor: isAnchor
                      ? "action.selected"
                      : isFD
                        ? "status.discovery.bg"
                        : "transparent",
                    ...(isFD && {
                      borderTop: "1px solid",
                      borderColor: "status.discovery.border",
                    }),
                    scrollMarginTop: 80,
                  }}
                >
                  {b.cells.map((_, i) => (
                    <Fragment key={lanes[i]?.id ?? i}>
                      {i > 0 ? (
                        <Gutter
                          change={lanes[i].noTrace ? null : changeOf(row, i)}
                          pageProps={phoneLaneProps(i, active)}
                        />
                      ) : null}
                      {renderCell(b, i, active)}
                    </Fragment>
                  ))}
                </Box>
              );
            })}
            <Box sx={{ height: 24 }} />
          </>
        ) : (
          <>
            {phone && !lanes.some((_, i) => unalignedLines(i).length)
              ? empty(template, active)
              : null}
            <Box
              data-oneview-row
              sx={{ display: "grid", gridTemplateColumns: template }}
            >
              {lanes.map((l, i) => (
                <Stack
                  key={l.id}
                  spacing={0.125}
                  {...phoneLaneProps(i, active)}
                  sx={{
                    px: 1.25,
                    py: 0.75,
                    borderLeft: i ? "1px solid" : 0,
                    borderColor: "divider",
                    minWidth: 0,
                  }}
                >
                  {unalignedLines(i).map((ln) => (
                    <OneStep
                      key={ln.n}
                      {...lineProps(built.rows[0].row, i, ln)}
                      onAcross={undefined}
                    />
                  ))}
                </Stack>
              ))}
            </Box>
          </>
        )
      }
    </LanesGrid>
  );
}

StepsView.propTypes = {
  built: PropTypes.object,
  lanes: PropTypes.array.isRequired,
  header: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  view: PropTypes.object.isRequired,
  setView: PropTypes.func.isRequired,
  diffOnly: PropTypes.bool,
  outline: PropTypes.object.isRequired,
  onAcross: PropTypes.func.isRequired,
  anchor: PropTypes.string,
  firstDifferenceRowId: PropTypes.string,
  query: PropTypes.string,
  shownRows: PropTypes.array,
  onQuery: PropTypes.func.isRequired,
  searchRef: PropTypes.object,
  diffNav: PropTypes.object.isRequired,
  scoreDifference: PropTypes.bool,
  comparisonIncomplete: PropTypes.bool,
  toolbarStart: PropTypes.node,
  onOpenSpan: PropTypes.func,
  onFixStep: PropTypes.func,
  // dataset integration FE-0: false for a lane Test a fix does not apply to (no button).
  canFixStep: PropTypes.func,
  toolbarEnd: PropTypes.node,
  toolbarMarker: PropTypes.node,
  phone: PropTypes.bool,
  fit: PropTypes.bool,
  pagerRef: PropTypes.object,
  onActiveLane: PropTypes.func,
  canOpenSpan: PropTypes.func,
  // IT-R2 G4 (additive): a line under the toolbar (the graph hint).
  toolbarBelow: PropTypes.node,
  fwNote: PropTypes.string,
  checkName: PropTypes.func,
  promptOf: PropTypes.func.isRequired,
  onOpenTrace: PropTypes.func.isRequired,
};
