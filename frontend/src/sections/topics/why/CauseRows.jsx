import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  Chip,
  Link,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import AlsoMoved from "./AlsoMoved";
import { PairedBars } from "./ChipPopover";
import DoseChart from "./DoseChart";
import ModelTable from "./ModelTable";
import PromptDiff from "./PromptDiff";
import { flashSx, useLeadFocus } from "./leadFocus";
import { LANE_ICON, formatPart, formatSpan, sourceTip } from "./whyApi";

// One row per measured part under the waterfall: the change's icon, name
// and when it landed (from the first to the last of changes that landed
// together), "Part cause" when it is not the cause, the points it
// explains (the waterfall's rounded value) and the two groups on the same
// days. The name's tooltip says which source it came from and when it
// landed; the name takes the focus, so the keyboard reaches it too. A row with more to show opens
// from its name: a prompt change's old → new lines, how the number followed
// the change's rollout, the other numbers the change moved (for a model
// change, as a table of the two models), and a release's notes.

// The design system's focus ring.
const focusRing = {
  "&.Mui-focusVisible, &:focus-visible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: 2,
  },
};

// A part that pulls the way of the whole change follows whether the change
// is for the worse; a part pulling the other way gets the other colour.
function pointsColor(shown, delta, worse) {
  if (worse === null || !shown) return "text.primary";
  const bad = shown * delta > 0 ? worse : !worse;
  return bad ? "status.danger.fg" : "status.success.fg";
}

// The same for a dose chart's line: whether the way it slopes is for the
// worse, null when it is flat or neither way is worse.
function doseWorse(sign, delta, worse) {
  if (worse === null || !sign || !delta) return null;
  if (sign * delta > 0) return worse;
  return !worse;
}

// The tools a release removed and added, as its marker named them: a chip
// each, "− docs_lookup" on the danger tint and "+ code_search" on the
// success tint, as the prompt diff marks its lines.
const TOOL_CHIP = {
  removed: {
    mark: "−",
    word: "Removed",
    sx: { bgcolor: "status.danger.bg", color: "status.danger.fg" },
  },
  added: {
    mark: "+",
    word: "Added",
    sx: { bgcolor: "status.success.bg", color: "status.success.fg" },
  },
};

function ReleaseTools({ tools }) {
  const removed = tools?.removed ?? [];
  const added = tools?.added ?? [];
  if (!removed.length && !added.length) return null;
  const chips = [
    ...removed.map((name) => ({ side: "removed", name })),
    ...added.map((name) => ({ side: "added", name })),
  ];
  return (
    <Box data-testid="why-release-tools">
      <Typography
        variant="s3"
        component="p"
        sx={{ color: "text.tertiary", mb: 0.5 }}
      >
        Tools
      </Typography>
      <Stack
        role="list"
        aria-label="Tools changed"
        direction="row"
        flexWrap="wrap"
        gap={0.75}
      >
        {chips.map(({ side, name }) => (
          <Chip
            key={`${side}:${name}`}
            role="listitem"
            size="small"
            label={`${TOOL_CHIP[side].mark} ${name}`}
            aria-label={`${TOOL_CHIP[side].word} ${name}`}
            data-side={side}
            sx={TOOL_CHIP[side].sx}
          />
        ))}
      </Stack>
    </Box>
  );
}

ReleaseTools.propTypes = {
  tools: PropTypes.shape({
    added: PropTypes.arrayOf(PropTypes.string),
    removed: PropTypes.arrayOf(PropTypes.string),
  }),
};

// A release's notes as text. Only an http(s) address links, and it opens
// apart from the page.
export function ReleaseNotes({ notes }) {
  if (!notes?.length) return null;
  return (
    <Box data-testid="why-release-notes">
      <Typography
        variant="s3"
        component="p"
        sx={{ color: "text.tertiary", mb: 0.5 }}
      >
        Release notes
      </Typography>
      <Stack component="ul" gap={0.25} sx={{ m: 0, p: 0, listStyle: "none" }}>
        {notes.map((note) => (
          <Stack
            key={note.key}
            component="li"
            direction="row"
            alignItems="baseline"
            gap={1}
            data-testid="why-release-note"
            sx={{ minWidth: 0 }}
          >
            <Typography
              variant="s3"
              component="span"
              sx={{ color: "text.tertiary", flexShrink: 0 }}
            >
              {note.name}
            </Typography>
            {note.href ? (
              <Link
                href={note.href}
                target="_blank"
                rel="noopener noreferrer"
                variant="s1"
                underline="hover"
                sx={{ overflowWrap: "anywhere", minWidth: 0 }}
              >
                {note.text}
              </Link>
            ) : (
              <Typography
                variant="s1"
                component="span"
                sx={{ overflowWrap: "anywhere", minWidth: 0 }}
              >
                {note.text}
              </Typography>
            )}
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}

ReleaseNotes.propTypes = {
  notes: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      name: PropTypes.string.isRequired,
      text: PropTypes.string.isRequired,
      href: PropTypes.string,
    }),
  ).isRequired,
};

// Whether this part is for the worse: as the whole change when it pulls the
// same way, the other way when it pulls against it; null when neither is
// known.
function partWorse(shown, delta, worse) {
  if (worse === null || typeof shown !== "number" || !delta) return null;
  return shown * delta > 0 ? worse : !worse;
}

function CauseRow({
  row,
  unit,
  digits,
  delta,
  worse,
  focus = null,
  noun = "traces",
}) {
  const [open, setOpen] = useState(false);
  const bodyId = useId();
  const diff = row.diff ?? [];
  const alsoMoved = row.alsoMoved ?? [];
  const table = row.modelTable ?? null;
  const notes = row.notes ?? [];
  const tools = row.tools ?? null;
  const toolCount = (tools?.added?.length ?? 0) + (tools?.removed?.length ?? 0);
  const dose = row.dose ?? null;
  const expandable =
    diff.length > 0 ||
    alsoMoved.length > 0 ||
    Boolean(table) ||
    notes.length > 0 ||
    toolCount > 0 ||
    !!dose;
  const { ref, flash } = useLeadFocus(
    focus,
    row.eventIds ?? (row.eventId ? [row.eventId] : []),
    setOpen,
    expandable,
  );
  const lane = row.lanes[0];
  const tip = sourceTip(row.lanes, row.at, row.until);
  const when = formatSpan(row.at, row.until);
  const name = (
    <>
      <Typography
        variant="s1"
        component="span"
        noWrap
        sx={{ fontWeight: 500, minWidth: 0 }}
      >
        {row.label}
      </Typography>
      {when && (
        <Typography
          variant="s3"
          component="span"
          noWrap
          data-testid="why-cause-when"
          sx={{ color: "text.tertiary", flexShrink: 0 }}
        >
          {when}
        </Typography>
      )}
    </>
  );
  return (
    <Box
      ref={ref}
      data-testid="why-cause-row"
      data-event={row.eventId ?? undefined}
      data-open={expandable && open ? "true" : undefined}
      data-flash={flash ? "true" : undefined}
      sx={{
        borderBottom: "1px solid",
        borderColor: "divider",
        ...flashSx(flash),
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        gap={1.5}
        sx={{ minHeight: 40, py: 0.75 }}
      >
        <Iconify
          icon={LANE_ICON[lane] ?? "solar:info-circle-linear"}
          width={16}
          aria-hidden
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Tooltip
          title={tip}
          describeChild
          disableHoverListener={!tip}
          disableFocusListener={!tip}
          arrow
        >
          {expandable ? (
            <ButtonBase
              aria-expanded={open}
              aria-controls={open ? bodyId : undefined}
              aria-label={[row.label, when].filter(Boolean).join(", ")}
              data-testid="why-cause-name"
              onClick={() => setOpen((value) => !value)}
              sx={{
                gap: 1,
                minWidth: 0,
                px: 0.5,
                mx: -0.5,
                borderRadius: "4px",
                "&:hover": { bgcolor: "action.hover" },
                ...focusRing,
              }}
            >
              {name}
              <Iconify
                icon="solar:alt-arrow-down-linear"
                width={16}
                aria-hidden
                sx={{
                  color: "text.tertiary",
                  flexShrink: 0,
                  transform: open ? "rotate(180deg)" : "none",
                }}
              />
            </ButtonBase>
          ) : (
            <Box
              component="span"
              tabIndex={tip ? 0 : undefined}
              data-testid="why-cause-name"
              sx={{
                display: "flex",
                alignItems: "baseline",
                gap: 1,
                minWidth: 0,
                borderRadius: "4px",
                ...focusRing,
              }}
            >
              {name}
            </Box>
          )}
        </Tooltip>
        {!row.cause && (
          <Chip size="small" variant="outlined" label="Part cause" />
        )}
        <Typography
          variant="s1"
          data-testid="why-cause-points"
          sx={{
            fontWeight: 600,
            fontVariantNumeric: "tabular-nums",
            color: pointsColor(row.shown, delta, worse),
            flexShrink: 0,
          }}
        >
          {formatPart(row.shown, unit, digits, true)}
        </Typography>
        <Box sx={{ flex: 1 }} />
        {row.comparison && (
          <PairedBars
            lane={lane}
            label={row.label}
            comparison={row.comparison}
            unit={unit}
            width={200}
            compact
            worse={partWorse(row.shown, delta, worse)}
            noun={noun}
          />
        )}
      </Stack>
      {expandable && open && (
        <Stack
          id={bodyId}
          gap={1.5}
          data-testid="why-cause-body"
          sx={{ pl: 3.5, pb: 1.5 }}
        >
          {diff.length > 0 && <PromptDiff lines={diff} title={row.diffTitle} />}
          {dose && (
            <DoseChart
              model={dose}
              worse={doseWorse(dose.sign, delta, worse)}
              eventId={row.eventId}
            />
          )}
          {/* The table holds the same measures as the chips. */}
          {table ? (
            <ModelTable table={table} />
          ) : (
            <AlsoMoved items={alsoMoved} />
          )}
          <ReleaseNotes notes={notes} />
          <ReleaseTools tools={tools} />
        </Stack>
      )}
    </Box>
  );
}

CauseRow.propTypes = {
  row: PropTypes.object.isRequired,
  unit: PropTypes.string,
  digits: PropTypes.number,
  delta: PropTypes.number,
  worse: PropTypes.bool,
  focus: PropTypes.object,
  noun: PropTypes.string,
};

export default function CauseRows({
  rows,
  unit = "",
  digits = 0,
  delta = 0,
  worse = null,
  focus = null,
  noun = "traces",
}) {
  if (!rows.length) return null;
  return (
    <Box data-testid="why-cause-rows" sx={{ mt: 2 }}>
      {rows.map((row) => (
        <CauseRow
          key={row.key}
          row={row}
          unit={unit}
          digits={digits}
          delta={delta}
          worse={worse}
          focus={focus}
          noun={noun}
        />
      ))}
    </Box>
  );
}

CauseRows.propTypes = {
  /** causeRows(result, model). */
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      lanes: PropTypes.arrayOf(PropTypes.string).isRequired,
      at: PropTypes.string,
      until: PropTypes.string,
      shown: PropTypes.number,
      cause: PropTypes.bool,
      diff: PropTypes.array.isRequired,
      diffTitle: PropTypes.string,
      alsoMoved: PropTypes.array,
      modelTable: PropTypes.object,
      notes: PropTypes.array,
      tools: PropTypes.object,
      dose: PropTypes.object,
    }),
  ).isRequired,
  unit: PropTypes.string,
  /** The waterfall's partDecimals, so the points match its bars. */
  digits: PropTypes.number,
  /** The whole change, which way the parts pull. */
  delta: PropTypes.number,
  worse: PropTypes.bool,
  /**
   * `{ eventId, n }`: the change a strip chip was double-clicked on; its
   * row opens, scrolls into view and is highlighted.
   */
  focus: PropTypes.shape({ eventId: PropTypes.string, n: PropTypes.number }),
  /** What the groups' counts count: "traces", or a topic's "sessions". */
  noun: PropTypes.string,
};
