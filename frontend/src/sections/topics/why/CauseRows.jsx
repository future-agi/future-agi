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
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import AlsoMoved from "./AlsoMoved";
import { PairedBars } from "./ChipPopover";
import DoseChart from "./DoseChart";
import LaneDetail from "./LaneDetail";
import ModelTable from "./ModelTable";
import PromptDiff from "./PromptDiff";
import { ReleaseNotes, ReleaseTools } from "./ReleaseDetail";
import RequestShares from "./RequestShares";
import { flashSx, useLeadFocus } from "./leadFocus";
import { LANE_ICON, formatPart, formatSpan, sourceTip } from "./whyApi";

// One row per measured part under the waterfall: the change's icon, name
// and when it landed (from the first to the last of changes that landed
// together), "Part cause" when it is not the cause (with "Open explanation"
// when that part, a topic, has its own saved explanation of the same
// number), the points it explains (the waterfall's rounded value) and the
// two groups on the same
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

// Whether this part is for the worse: as the whole change when it pulls the
// same way, the other way when it pulls against it; null when neither is
// known.
function partWorse(shown, delta, worse) {
  if (worse === null || typeof shown !== "number" || !delta) return null;
  return shown * delta > 0 ? worse : !worse;
}

// The changes a row of changes that landed together stands for, one line
// each: its lane's icon, its name and when it landed, then its gateway
// rule or document and its release notes. The page cannot split the part
// between them, so each has no points of its own.
function JointMembers({ members, noun }) {
  return (
    <Stack gap={1} data-testid="why-joint-members">
      <Typography variant="s3" sx={{ color: "text.secondary" }}>
        These changes landed together, so their parts cannot be told apart.
      </Typography>
      {members.map((member) => (
        <Stack key={member.id} gap={0.5} data-testid="why-joint-member">
          <Stack direction="row" alignItems="center" gap={1}>
            <Iconify
              icon={LANE_ICON[member.lane] ?? "solar:info-circle-linear"}
              width={13}
              aria-hidden
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
            <Typography variant="s1" sx={{ fontWeight: 500 }}>
              {member.label}
            </Typography>
            {member.at && (
              <Typography variant="s3" sx={{ color: "text.tertiary" }}>
                {formatSpan(member.at)}
              </Typography>
            )}
          </Stack>
          <LaneDetail detail={member.detail ?? null} noun={noun} />
          <ReleaseNotes notes={member.notes ?? []} />
        </Stack>
      ))}
    </Stack>
  );
}

JointMembers.propTypes = {
  members: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
      lane: PropTypes.string,
      at: PropTypes.string,
      detail: PropTypes.object,
      notes: PropTypes.array,
    }),
  ).isRequired,
  noun: PropTypes.string,
};

function CauseRow({
  row,
  unit,
  digits,
  delta,
  worse,
  focus = null,
  noun = "traces",
  projectId = null,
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
  const shares = row.shares ?? [];
  const detail = row.detail ?? null;
  // Changes that landed together: what each one is, when it landed, and
  // its rule, document or notes.
  const members = row.members ?? [];
  const expandable =
    members.length > 0 ||
    diff.length > 0 ||
    alsoMoved.length > 0 ||
    Boolean(table) ||
    notes.length > 0 ||
    toolCount > 0 ||
    shares.length > 0 ||
    Boolean(detail) ||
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
      // A row of changes that landed together is found by its first, so
      // its waterfall bar opens it as a single change's bar does.
      data-event={row.eventId ?? row.eventIds?.[0] ?? undefined}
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
          width={14}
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
                width={14}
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
        {!row.cause && row.explanationId && projectId && (
          <Link
            component={RouterLink}
            to={paths.dashboard.insightsHub.why(projectId, row.explanationId)}
            variant="s2"
            underline="hover"
            aria-label={`Open the explanation of ${row.label}`}
            data-testid="why-cause-story"
            sx={{ flexShrink: 0 }}
          >
            Open explanation
          </Link>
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
          {members.length > 0 && <JointMembers members={members} noun={noun} />}
          {diff.length > 0 && (
            <PromptDiff
              lines={diff}
              title={row.diffTitle}
              kind={row.diffKind === "eval" ? "eval" : "prompt"}
            />
          )}
          <LaneDetail detail={detail} noun={noun} />
          <RequestShares rows={shares} />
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
  projectId: PropTypes.string,
};

export default function CauseRows({
  rows,
  unit = "",
  digits = 0,
  delta = 0,
  worse = null,
  focus = null,
  noun = "traces",
  projectId = null,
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
          projectId={projectId}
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
      // A gateway's rule or a knowledge-base document (laneDetail).
      detail: PropTypes.object,
      // A new kind of request's cause: each topic's share before and after.
      shares: PropTypes.array,
      // A topic part's own saved explanation of the same number.
      explanationId: PropTypes.string,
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
  /** The explanation's project, for a part's link to its own explanation. */
  projectId: PropTypes.string,
};
