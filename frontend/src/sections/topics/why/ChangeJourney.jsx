import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  Collapse,
  IconButton,
  Link,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import TopicExamples from "./TopicExamples";
import {
  changeDayWindows,
  comparesStretches,
  dailyOnset,
  formatPair,
  formatValue,
  unitOf,
} from "./whyApi";
import { rescoredResult } from "./whyRescore";

const dimensions = {
  code_sha: "Code revision",
  service_version: "Service release",
  project_version: "Project version",
  agent_version: "Agent version",
  prompt_version: "Prompt",
  model: "Model",
  provider: "Provider",
  tool_name: "Tool called",
  tool_version: "Tool version",
  kb_version: "Knowledge base",
  gateway_route: "Gateway route",
  evaluator_version: "Evaluator",
  config_version: "Configuration",
  environment: "Environment",
};
const symptomNames = {
  span_error: "Recorded errors",
  evaluation_failed: "Failed evaluations",
  no_tool: "No tool call",
  silent_failure: "Silent failures",
  escalated: "Escalated",
  unresolved: "Unresolved",
  abandoned: "Abandoned",
  partially_resolved: "Partly resolved",
};
const missing = {
  // The server compares the records nearest the change when there are more
  // than it reads: this is one hour or day with more on its own, or a
  // snapshot from before it did. Nothing on the page can narrow the window.
  too_large: "Too many records to compare versions around this change.",
  population_changed:
    "The source records changed or are incomplete. Version comparisons are unavailable.",
  no_versions: "No version identifiers were recorded in this selection.",
  no_exposure: "This Ask result contains no version assignments.",
  unavailable: "Could not read version evidence for this selection.",
};
const dateFormat = new Intl.DateTimeFormat("en-US", {
  timeZone: "UTC",
  month: "short",
  day: "numeric",
});
const hourFormat = new Intl.DateTimeFormat("en-US", {
  timeZone: "UTC",
  month: "short",
  day: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});
const date = (v, hour = false) => {
  const ms = Date.parse(v);
  return Number.isFinite(ms)
    ? (hour ? hourFormat : dateFormat).format(ms)
    : "–";
};
const num = (v) => (Number.isFinite(v) ? v.toLocaleString("en-US") : "–");
const pct = (v) =>
  Number.isFinite(v)
    ? v.toLocaleString("en-US", { maximumFractionDigits: 1 }) + "%"
    : "–";
const label = (v, k) =>
  k === "code_sha" && /^[\da-f]{7,64}$/i.test(v) ? v.slice(0, 8) : v;
const inline = {
  direction: "row",
  alignItems: "center",
  gap: 1,
  flexWrap: "wrap",
};
const small = { typography: "s1", color: "text.secondary" };
// Dates, counts and record shares under a value.
const fine = { typography: "s3", color: "text.secondary" };
const bold = { fontWeight: 600 };
function safeURL(raw) {
  try {
    const url = new URL(raw);
    return url.protocol === "https:" &&
      !url.hostname.endsWith(".invalid") &&
      !url.username &&
      !url.password &&
      !url.search &&
      !url.hash
      ? url.href
      : null;
  } catch {
    return null;
  }
}
const bucketMs = (hour) => (hour ? 3600000 : 86400000);

/**
 * The level before the change (`side` 0) or the one it moved to (1), as the
 * title gives it: the change's own two stretches. A stretch that counts its
 * sessions (`n`) was read over all of them at once, from its first minute to
 * its last. A snapshot saved before the server kept to these averages every
 * level before the change, or since it, the ones it came back to included.
 */
function titled(result, period, side, hour) {
  const level = result?.change?.segments?.[side];
  if (!Number.isFinite(level?.mean)) return period;
  if (Number.isFinite(level.n)) {
    const { mean: value, n, start, end } = level;
    return { ...period, value, n, start, last: Date.parse(end) + 1000 };
  }
  const start = Date.parse(level.start);
  const end = Date.parse(level.end) + bucketMs(hour);
  const from = Date.parse(period.start);
  if (!(start > from) && !(end < Date.parse(period.end))) return period;
  const first = start > from ? start : from;
  const points = result.series?.points ?? [];
  const n = points
    .filter((p) => Date.parse(p?.t) >= first)
    .filter((p) => Date.parse(p.t) < end)
    .reduce((sum, p) => sum + (Number(p.n) || 0), 0);
  return {
    ...period,
    value: level.mean,
    start: new Date(first).toISOString(),
    end: new Date(end).toISOString(),
    n,
  };
}

// `days` are the period's days as the rest of the page names them; by the
// hour, or without them, its own first and last time. `text` is its level as
// the title writes it.
function Phase({ name, period, unit, tone, hour, days = "", text = null }) {
  const last = period.last ?? Date.parse(period.end) - bucketMs(hour);
  const showRange = Number.isFinite(last) && last > Date.parse(period.start);
  const count = period.n;

  return (
    <Box sx={{ minWidth: 0, flex: 1, px: { xs: 0.5, sm: 1.5 }, py: 0.25 }}>
      <Typography component="div" variant="s1" color="text.secondary">
        {name}
      </Typography>
      <Typography
        component="div"
        variant="m1"
        sx={{
          fontWeight: 600,
          color: tone,
          fontVariantNumeric: "tabular-nums",
          overflowWrap: "anywhere",
        }}
      >
        {text ?? formatValue(period.value, unit, unit === "%" ? 1 : null)}
      </Typography>
      <Box sx={fine}>
        {(!hour && days) || (
          <>
            {date(period.start, hour)}
            {showRange && " – " + date(new Date(last).toISOString(), hour)}
          </>
        )}{" "}
        · n={num(count)}
      </Box>
    </Box>
  );
}
Phase.propTypes = {
  name: PropTypes.string,
  period: PropTypes.object.isRequired,
  unit: PropTypes.string,
  tone: PropTypes.string,
  hour: PropTypes.bool,
  days: PropTypes.string,
  text: PropTypes.string,
};
function Revision({ value, field }) {
  return (
    <Box
      title={value}
      component="span"
      sx={{
        fontFamily: field === "code_sha" ? "monospace" : "inherit",
        fontWeight: 500,
        overflowWrap: "anywhere",
      }}
    >
      {label(value, field)}
    </Box>
  );
}
Revision.propTypes = {
  value: PropTypes.string.isRequired,
  field: PropTypes.string,
};
// A close timestamp alone does not establish that the release touched this traffic.
function matchesRelease(note, changes) {
  const key = {
    code: "code_sha",
    model: "model",
    prompt: "prompt_version",
    config: "config_version",
    agent: "agent_version",
    tool: "tool_version",
    release: "service_version",
    gateway: "gateway_route",
    kb: "kb_version",
    eval: "evaluator_version",
  }[note.component];
  return (
    !note.after_boundary &&
    note.previous &&
    note.current &&
    changes.some(
      (r) =>
        r.key === key &&
        r.before.label === note.previous &&
        r.after.label === note.current,
    )
  );
}
function Release({ note }) {
  const href = safeURL(note.url);
  const key = note.component === "code" ? "code_sha" : note.component;
  return (
    <Stack
      gap={0.4}
      sx={{
        borderLeft: 2,
        borderColor: "divider",
        pl: 1.5,
        overflowWrap: "anywhere",
      }}
    >
      <Stack {...inline}>
        <Typography variant="s1" sx={bold}>
          {note.name}
        </Typography>
        <Box sx={small}>
          {note.kind_note === "rollback" ? "Rollback · " : ""}
          {date(note.at, true)} UTC
          {note.after_boundary ? " · After the change" : ""}
        </Box>
        {href && (
          <Link
            href={href}
            target="_blank"
            rel="noopener noreferrer"
            variant="s1"
            underline="hover"
          >
            View change ↗
          </Link>
        )}
      </Stack>
      {note.summary && (
        <Typography variant="s1" sx={{ overflowWrap: "anywhere" }}>
          {note.summary}
        </Typography>
      )}
      {(note.previous || note.current) && (
        <Box sx={small}>
          {dimensions[key] || note.component || "Revision"} ·{" "}
          <Revision value={note.previous || "Unknown"} field={key} /> →{" "}
          <Revision value={note.current || "Unknown"} field={key} />
        </Box>
      )}
    </Stack>
  );
}
Release.propTypes = { note: PropTypes.object.isRequired };
function Observation({ side, field }) {
  return (
    <Stack gap={0.3} sx={{ minWidth: 0, overflowWrap: "anywhere" }}>
      <Revision field={field} value={side.label} />
      {side.n !== side.total && (
        <Box sx={fine}>
          {num(side.n)} / {num(side.total)} records
        </Box>
      )}
    </Stack>
  );
}
Observation.propTypes = {
  side: PropTypes.object.isRequired,
  field: PropTypes.string,
};
const columns = {
  display: "grid",
  gridTemplateColumns: "minmax(70px,0.74fr) repeat(2,minmax(0,1fr))",
  columnGap: 1.5,
  alignItems: "center",
  typography: "s1",
  py: 1,
};
// How the verdict was checked beyond timing, when its second check passed:
// "same_days" for a cause compared with the sessions on the same days
// without it, "rescore" for an eval change the same sessions re-scored by
// both versions back, "mix" for a new kind of request split from the same
// requests by topic. The journey's own record counts then add nothing to
// the cause, and its caveats about timing would contradict the verdict.
// Null for anything else.
function provedBy(result) {
  const checks = Array.isArray(result?.checks) ? result.checks : [];
  const passed = checks.some(
    (check) => check?.id === "same_days" && check?.state === "pass",
  );
  if (!passed) return null;
  return PROOF_OF[result?.verdict?.kind] ?? null;
}

const PROOF_OF = { cause: "same_days", eval_changed: "rescore", mix: "mix" };
const PROOF = {
  same_days: {
    title: "Compared on the same days",
    note: "The cause above was compared with the sessions on the same days that did not have it.",
  },
  rescore: {
    title: "Re-scored on the same sessions",
    note: "The cause above was checked by scoring the same sessions with both versions of the eval.",
  },
  mix: {
    title: "Split by kind of request",
    note: "The cause above is a new kind of request, split from the same requests by topic.",
  },
};

// The proof's title and note; a re-score's name what it scored by its own
// word ("traces" for the project's number, "sessions" for a topic's).
function proofText(proof, rescore) {
  const words = PROOF[proof];
  const unit = rescore?.unit;
  if (proof !== "rescore" || typeof unit !== "string" || !unit.trim()) {
    return words;
  }
  const noun = unit.trim();
  return {
    title: `Re-scored on the same ${noun}`,
    note: `The cause above was checked by scoring the same ${noun} with both versions of the eval.`,
  };
}

function Changes({ items, quality, compared = false }) {
  if (!items.length && compared) return null;
  if (!items.length)
    return (
      <Typography variant="s1" color="text.secondary">
        {missing[quality] || "No version shift met the evidence threshold."}
      </Typography>
    );
  return (
    <Box>
      <Box
        sx={{
          ...columns,
          color: "text.secondary",
          borderBottom: 1,
          borderColor: "divider",
          pt: 0,
        }}
      >
        <span>Observed</span>
        <span>Before</span>
        <span>After</span>
      </Box>
      {items.map((row) => (
        <Box
          key={row.key}
          sx={{
            borderBottom: 1,
            borderColor: "divider",
            "&:last-child": { borderBottom: 0 },
          }}
        >
          <Box sx={columns}>
            <Box sx={{ fontWeight: 500 }}>{dimensions[row.key] || row.key}</Box>
            <Observation side={row.before} field={row.key} />
            <Observation side={row.after} field={row.key} />
          </Box>
          {row.overlap && (
            <Box sx={{ ...small, pb: 1 }}>
              Concurrent miss rate · {pct(row.overlap.old_rate)} vs{" "}
              {pct(row.overlap.new_rate)} · {num(row.overlap.overlap)} matched
              per version
            </Box>
          )}
        </Box>
      ))}
    </Box>
  );
}
Changes.propTypes = {
  items: PropTypes.array.isRequired,
  quality: PropTypes.string,
  compared: PropTypes.bool,
};

export default function ChangeJourney({
  explanation,
  transition,
  onTransition,
}) {
  const [localChoice, setChoice] = useState(0);
  const choice = transition ?? localChoice;
  const [expandedAt, setExpandedAt] = useState(null);
  const more = expandedAt === choice;
  const setMore = (expanded) => setExpandedAt(expanded ? choice : null);
  const saved = explanation.result?.change_journey;
  const first = saved?.transitions?.[0];
  const updated = explanation.recovery_evidence?.transitions?.[0];
  const second = updated || saved?.transitions?.[1];
  // A return read from buckets that held no rows (n 0) is no evidence the
  // number came back: an older snapshot read hours past its latest data as
  // zero. Only the change itself is kept then.
  const steps = [first, second].filter(
    (s, i) => s?.before && s?.after && (i === 0 || s.after.n !== 0),
  );
  if (!steps.length) return null;
  const selected = steps[choice] ? choice : 0;
  const step = steps[selected];
  const changes = Array.isArray(step.changes) ? step.changes : [];
  const stable = Array.isArray(step.stable) ? step.stable : [];
  // The records the versions were read from: every one of both periods, or
  // those nearest the change when there were more than one read takes.
  const read = step.read ?? { before: step.before.n, after: step.after.n };
  const notes = (
    Array.isArray(explanation.change_context) ? explanation.change_context : []
  )
    .filter((m) => m.transition === selected)
    .sort(
      (a, b) =>
        Number(Boolean(matchesRelease(b, changes))) -
        Number(Boolean(matchesRelease(a, changes))),
    );
  const bad = steps[0].kind === "regression";
  const improved = steps[0].kind === "improvement";
  const last = steps.length > 1 ? steps[1] : null;
  const unit = unitOf(explanation.result),
    hour = explanation.request?.window?.bucket === "hour";
  // The days either side of the change, as the levels under the chart name
  // them, and whether the levels were read over all of them at once.
  const days = changeDayWindows(explanation);
  const whole = comparesStretches(explanation.result);
  // Two stretches that meet inside a day: the later one is drawn, and its
  // level named, from the first whole day in it, so its start is that day too.
  const firstDay =
    whole && !hour && selected === 0 ? dailyOnset(explanation.result) : null;
  const startsAt =
    firstDay === null ? step.at : new Date(firstDay).toISOString();
  const was = titled(explanation.result, steps[0].before, 0, hour);
  const movedTo = titled(explanation.result, steps[0].after, 1, hour);
  // Any unit but a rate keeps the digits that tell the two apart, as the
  // title does: a cost of $0.0002, not "$0". Two rates have the same decimals:
  // "75.2%" beside "70.0%", not "70%".
  const rates = [was.value, movedTo.value].map((value) =>
    Number(value).toFixed(1),
  );
  const tenths = rates.some((text) => !text.endsWith(".0"));
  const [wasText, movedToText] =
    unit !== "%"
      ? formatPair(was.value, movedTo.value, unit)
      : tenths
        ? rates.map((text) => `${text}%`)
        : [];
  const titles = [
    bad ? "What failed" : improved ? "What improved" : "What changed",
    bad ? "What changed at recovery" : "What changed on return",
  ];
  const reverted =
    last && !updated && explanation.truth_status === "still_true";
  const tool = changes.find((c) => c.key === "tool_name");
  const concurrent = changes.find((c) => c.overlap);
  // The cause was compared on the same days: the journey says that rather
  // than doubt the verdict, and with no version shift of its own to show it
  // is titled for that comparison.
  // Only the failing step: at recovery the caveat is about which edit fixed
  // it, which the comparison does not say.
  // An eval change's re-score is read beside the snapshot, as the page's
  // checks read it.
  const proof =
    selected === 0
      ? provedBy(rescoredResult(explanation) ?? explanation.result)
      : null;
  const sameDays = Boolean(proof);
  const compared = !changes.length && sameDays;
  // A re-score says what it scored in its own word ("traces"), as its
  // grid, flip bar and sign test do.
  const proofWords = proof ? proofText(proof, explanation?.rescore) : null;
  const title =
    tool &&
    tool.after.n === tool.after.total &&
    tool.before.n === tool.before.total
      ? (step.kind === "recovery"
          ? "Tool at recovery"
          : "Tool during the change") +
        " · " +
        tool.after.label
      : changes.length
        ? changes.length === 1
          ? dimensions[changes[0].key] + " changed"
          : changes.length + " changes observed together"
        : compared
          ? proofWords.title
          : notes.length
            ? "Recorded near the change"
            : "No verified version difference";
  const note =
    changes.length > 1 && !concurrent
      ? "These changes coincided. Their individual effects are unresolved."
      : concurrent
        ? "Matched on time and other recorded versions. Unmeasured differences may remain."
        : sameDays
          ? proofWords.note
          : "Timing and release notes alone cannot establish cause.";
  const firstTone = bad
    ? "status.danger.fg"
    : improved
      ? "status.success.fg"
      : "text.primary";
  return (
    <Stack
      component="section"
      aria-label="Failure and recovery"
      spacing={1.5}
      sx={{
        py: 2.5,
        fontVariantNumeric: "tabular-nums",
      }}
    >
      <Stack {...inline}>
        <Typography component="h3" variant="m3" sx={{ ...bold, flexGrow: 1 }}>
          {bad ? "Failure and recovery" : "Change history"}
        </Typography>
        <Box sx={small}>
          {explanation.request?.metric?.run_id
            ? "Saved sample"
            : updated
              ? "Rechecked on later data"
              : "Observed window"}{" "}
          · UTC
        </Box>
        <Tooltip
          title={`${
            whole
              ? "Each level counts every reading of its days alike"
              : "Averages of closed time buckets"
          }; n counts readings. Recovered: the level is back past the change's midpoint, from the first bucket shown.`}
        >
          <IconButton
            size="small"
            aria-label="How recovery is measured"
            sx={{ color: "text.disabled" }}
          >
            <Iconify icon="solar:info-circle-linear" width={13} />
          </IconButton>
        </Tooltip>
      </Stack>
      <Stack
        direction="row"
        sx={{
          "& > div:first-of-type": { pl: 0 },
          "& > div + div": { borderLeft: 1, borderColor: "divider" },
        }}
      >
        <Phase
          period={was}
          unit={unit}
          name="Baseline"
          hour={hour}
          days={days?.before}
          text={wasText}
        />
        <Phase
          period={movedTo}
          unit={unit}
          name={bad ? "Regression" : improved ? "Improved" : "After"}
          tone={firstTone}
          hour={hour}
          days={days?.after}
          text={movedToText}
        />
        {last && (
          <Phase
            period={last.after}
            unit={unit}
            name={bad ? "Recovery" : "Return"}
            tone={bad ? "status.success.fg" : "text.primary"}
            hour={hour}
          />
        )}
      </Stack>
      {reverted && (
        <Typography variant="s1" sx={{ color: "status.warning.fg" }}>
          The original change returned after this snapshot.
        </Typography>
      )}
      <Stack {...inline} sx={{ gap: 0.75 }}>
        {/* Toggles on the theme's tokens: the one picked sits on the
            selected tint, the others are plain outlined. */}
        {steps.map((s, i) => (
          <ButtonBase
            key={s.at}
            aria-pressed={i === selected}
            onClick={() => {
              if (onTransition) onTransition(i);
              else setChoice(i);
              setMore(false);
            }}
            sx={{
              typography: "s1",
              fontWeight: 500,
              height: 28,
              px: 1.25,
              border: "1px solid",
              borderRadius: "4px",
              borderColor: "divider",
              bgcolor: i === selected ? "action.selected" : "transparent",
              color: i === selected ? "text.primary" : "text.secondary",
              "&:hover": {
                bgcolor: i === selected ? "action.selected" : "action.hover",
              },
              "&:focus-visible": {
                outline: (theme) => `2px solid ${theme.palette.border.focus}`,
                outlineOffset: 1,
              },
            }}
          >
            {titles[i]}
          </ButtonBase>
        ))}
        <Box sx={{ ...small, ml: "auto" }}>
          {date(startsAt, hour)} ·{" "}
          {selected
            ? "Return detected"
            : whole
              ? "Later period starts"
              : "Change detected"}
        </Box>
      </Stack>
      <Box
        sx={{
          display: "grid",
          gap: { xs: 1.5, md: 3 },
          gridTemplateColumns: {
            xs: "minmax(0,1fr)",
            md: "minmax(0,1fr) minmax(0,1.35fr)",
          },
        }}
      >
        <Stack gap={1.25} sx={{ minWidth: 0 }}>
          <Typography
            variant="m3"
            component="h4"
            sx={{ ...bold, overflowWrap: "anywhere" }}
          >
            {title}
          </Typography>
          {step.symptoms?.length > 0 && (
            <Stack gap={0.5}>
              {step.symptoms.slice(0, 2).map((r) => (
                <Stack
                  {...inline}
                  justifyContent="space-between"
                  key={r.key}
                  sx={{ ...small, pr: 1 }}
                >
                  <Box component="span">{symptomNames[r.key] || r.key}</Box>
                  <Box
                    component="span"
                    sx={{ color: "text.primary", fontWeight: 500 }}
                  >
                    {num(r.before)} / {num(read.before)} → {num(r.after)} /{" "}
                    {num(read.after)}
                  </Box>
                </Stack>
              ))}
            </Stack>
          )}
          {notes.length > 0 && (
            <Stack gap={1}>
              <Typography variant="s1" color="text.secondary">
                {matchesRelease(notes[0], changes)
                  ? "Release note · revisions match"
                  : "Project release notes"}
              </Typography>
              <Release note={notes[0]} />
            </Stack>
          )}
          <Box sx={small}>{note}</Box>
        </Stack>
        <Stack gap={0.5} sx={{ minWidth: 0 }}>
          <Changes items={changes} quality={step.quality} compared={compared} />
          {/* The symptoms beside it are counted in those records too. */}
          {step.read && (!compared || step.symptoms?.length > 0) && (
            <Box sx={fine} data-testid="why-journey-nearest">
              {`${compared ? "Counted in" : "Versions read from"} the ${num(
                read.before + read.after,
              )} records ${
                whole ? "of the whole days " : ""
              }nearest the change.`}
            </Box>
          )}
        </Stack>
      </Box>
      <Stack {...inline}>
        <Box
          sx={{ ...small, flex: 1, minWidth: 140, overflowWrap: "anywhere" }}
        >
          {stable.length
            ? "Unchanged · " +
              stable
                .slice(0, 3)
                .map(
                  (x) =>
                    (dimensions[x.key] || x.key) + " " + label(x.label, x.key),
                )
                .join(" · ")
            : ""}
        </Box>
        <Button
          size="small"
          color="inherit"
          aria-expanded={more}
          onClick={() => setMore(!more)}
        >
          {more ? "Hide details" : "Evidence details"}
        </Button>
      </Stack>
      <Collapse in={more} unmountOnExit>
        <Stack gap={1}>
          {notes.slice(1).map((m, i) => (
            <Release note={m} key={i} />
          ))}
          {changes.map((r) => (
            <Typography
              key={r.key}
              variant="s1"
              sx={{ overflowWrap: "anywhere" }}
            >
              {dimensions[r.key]} · {r.after.label} · share of known values{" "}
              {pct(100 * r.from_share)} → {pct(100 * r.to_share)} · recorded{" "}
              {r.coverage?.[0]} / {r.before.total} before and {r.coverage?.[1]}{" "}
              / {r.after.total} after
              {Number.isFinite(r.before.misses) &&
                Number.isFinite(r.after.misses) &&
                ` · Misses by version ${num(r.before.misses)}/${num(r.before.measured)} → ${num(r.after.misses)}/${num(r.after.measured)}`}
            </Typography>
          ))}
          {stable.slice(3).map((r) => (
            <Typography
              variant="s1"
              key={r.key}
              sx={{ overflowWrap: "anywhere" }}
            >
              {dimensions[r.key]} unchanged · {r.label}
            </Typography>
          ))}
          <Box sx={small}>
            Each row compares the versions that lost and gained the most share.
            We require five observations per side and a gain of at least ten
            percentage points. A record can appear in several rows.
          </Box>
          {concurrent && (
            <Box sx={small}>
              Each shared time and deployment group is weighted by its smaller
              sample. Tool choice may be a consequence of the change and is
              excluded from matching.
            </Box>
          )}
          <Box sx={small}>
            Release notes are project context within the preceding 24 hours and
            the change bucket. Observations come from the selected metric. A
            return to baseline does not establish which edit worked.
          </Box>
        </Stack>
      </Collapse>
      {explanation.request?.metric?.type === "topic_measure" &&
        explanation.request.metric.id === "resolution_rate" &&
        explanation.request.metric.run_id &&
        explanation.project_id &&
        !explanation.request.scope?.filter_count &&
        changes.length > 0 &&
        step.quality === "observed" && (
          <TopicExamples key={step.at} explanation={explanation} step={step} />
        )}
    </Stack>
  );
}
ChangeJourney.propTypes = {
  explanation: PropTypes.object.isRequired,
  transition: PropTypes.number,
  onTransition: PropTypes.func,
};
