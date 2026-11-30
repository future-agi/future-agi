import { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate, useParams } from "react-router-dom";
import Iconify from "src/components/iconify";
import {
  Box,
  Button,
  Checkbox,
  Collapse,
  IconButton,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { StatusDot } from "../components/primitives";
import { readinessOf } from "../_mock/readiness";
import { PAIR_CHECK_LIMIT_MIN } from "../_mock/compatibility";
import { ago } from "../agents/agentViewUtils";
import {
  codeFixOf,
  fieldFixOf,
  fixKindOf,
  fixLabelOf,
  shortFixLabel,
} from "./fixKinds";
import { agentIdOf } from "../_mock/agentRegistry";
import { getEnvironment } from "../_mock/environments";
import { runPlanHref } from "../_mock/runPlanLink";
import { useSimStore } from "../store";
import { connectedAgentPath } from "../improvements/improvementNav";
import BuilderFixChat, { builderPromptFor } from "./BuilderFixChat";

/*
  Ready to run (plan T06; runs.md step 1): the short panel in Run setup for
  this agent version on this environment. Not a report, no score, no cost.

  30 Nov (user: "make our Ready to run exactly like Jaya's", PR #4135
  ReadyToRunSection + FixGroups): one bordered card. Its header counts the
  blockers and always has Re-check. The open lines sit in three groups by
  who fixes them — Needs you, Builder chat can fix (ticked, sent together
  or one at a time), Re-check to confirm — each line one row that opens on
  what we saw, the fix, what changes once fixed and the scenarios that
  wait on it. Known limits of where the agent runs are lines under the
  groups, then one Also ready line.
*/
const COPY = {
  title: "Ready to run",
  blockers: (n) =>
    n ? `${n} blocker${n === 1 ? "" : "s"} to fix` : "No blocker",
  recheck: "Re-check",
  checking: "Checking…",
  checkingPair: "Checking these versions together…",
  groups: {
    needs_you: "Needs you",
    builder: "Builder chat can fix",
    recheck: "Re-check to confirm",
  },
  groupHints: {
    needs_you: "Only you can change these",
    builder: "The builder chat can make these changes",
    recheck: "Checking again settles these",
  },
  grid: {
    saw: "What we saw",
    fix: "Fix",
    would: "Once fixed",
    waits: "Waits on it",
    checks: "What it checks",
    lastCheck: "Last check",
    why: "Why again",
  },
  /* What each area's check looks at, for an opened re-check line. */
  checks: {
    start: "The agent starts in the test world and answers a first message.",
    tools: "Each tool call lands in the test world, not production.",
    reset: "The world goes back to its seeded state between scenarios.",
    cancel: "A run can be stopped part way through.",
    evidence: "The run records what the scenario checks need to read.",
    grading: "Each scenario has a check that can grade it.",
  },
  sendSelected: "Fix with builder chat",
  fixOne: "Fix just this one",
  sendsToChat: "Sends this to the builder chat",
  saveAndRecheck: "Save and re-check",
  fieldNote:
    "Only this value changes; everything else on the agent keeps its value. Saving checks the pair again.",
  recheckPair: "Re-check this pair",
  openAgent: "Open the agent",
  selectAll: "Select every line the builder chat can fix",
  selectLine: (label) => `Fix ${label.toLowerCase()} with the builder chat`,
  details: (label) => `Details for ${label}`,
  blockedCount: (n) => `${n} blocked`,
  affected: (n) => `${n} affected`,
  moreReady: (labels, all) =>
    `${all ? "All ready" : "Also ready"}: ${labels.join(", ")}`,
  notGradable: (n) =>
    `${n} scenario${n === 1 ? " has" : "s have"} no check that can grade it`,
  fixed: "Fixed",
  states: {
    unchecked: "Not checked yet for these versions",
    checking: "Checking these versions · runs wait until it finishes",
    failed: (reason) =>
      `Last check failed${reason ? `: ${reason}` : ""} · runs wait until a check passes`,
    timedOut: `Last check ran past ${PAIR_CHECK_LIMIT_MIN} min · runs wait until a check passes`,
    ours: (reason) =>
      reason
        ? `Check unavailable: ${reason} · runs aren't held`
        : "Check unavailable on our side · runs aren't held",
  },
};

const GROUP_ICON = {
  needs_you: "solar:user-linear",
  builder: "solar:chat-round-dots-linear",
  recheck: "solar:refresh-linear",
};

/* A line's status as a dot: blocked red, re-check amber, not checked hollow. */
const DOT = {
  blocked: { dot: "failed" },
  stale: { dot: "flaky" },
  untested: { dot: "queued", hollow: true },
  partial: { dot: "flaky" },
  unavailable: { dot: "queued", hollow: true },
  supported: { dot: "passed" },
};
const STATUS_WORD = {
  partial: "Partial",
  untested: "Untested",
  unavailable: "Unavailable",
};
/* The note line's dot: info while it waits, danger when it holds the run. */
const NOTE_DOT = {
  unchecked: { dot: "queued", hollow: true },
  checking: { dot: "running" },
  failed: { dot: "failed" },
  timedOut: { dot: "failed" },
  ours: { dot: "flaky" },
};

const lineSx = {
  borderTop: "1px solid",
  borderColor: "divider",
  px: 1.5,
  py: 1,
};
const boxSx = {
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "8px",
};
const gridSx = {
  display: "grid",
  gridTemplateColumns: "96px minmax(0, 1fr)",
  columnGap: 1.5,
  rowGap: 0.75,
};

const WAITS_NAMES = 3;
const namesOf = (ids, titleOf) => {
  /* Two scenarios can share a title; name each title once. */
  const names = [...new Set(ids.map(titleOf).filter(Boolean))].map((t) =>
    t.replace(/\.$/, ""),
  );
  if (names.length <= WAITS_NAMES) return names.join(", ");
  return `${names.slice(0, WAITS_NAMES).join(", ")} and ${names.length - WAITS_NAMES} more`;
};
const firstSentence = (d) =>
  String(d || "")
    .split(/\s+—\s+|(?<=\.)\s/)[0]
    .replace(/\.$/, "");
const lower = (s) => String(s || "").toLowerCase();
const sentenceOf = (t) => {
  const x = String(t || "");
  return x ? `${x.charAt(0).toUpperCase()}${x.slice(1)}` : "";
};
const BUILDER = ["tools", "release", "rebuild"];
/* Short names for the areas, as the one-line summaries use them. */
const SHORT = {
  start: "start",
  tools: "tools",
  reset: "reset",
  cancel: "stop",
  evidence: "evidence",
};
/* A stated limit of where the agent runs: nothing to fix. */
const isLimit = (a) =>
  a.status === "partial" &&
  ["tools", "reset", "cancel", "evidence"].includes(a.id);
/* Measured by a real run's Stop, not by a check (TH-8890). */
const onStop = (a) =>
  a.fixRow?.status === "untested" && !!a.fixRow?.measuredOnStop;
/* What changed since a stale row was checked, in a few words. */
const staleReasonOf = (a) => {
  const d = String(a.staleRow?.detail || "");
  if (/^Fix applied/.test(d)) return "A fix was applied, not re-checked yet";
  return sentenceOf(
    d
      .replace(/^Was Supported\.\s*/, "")
      .replace(/\s+—\s+re-check.*$/, "")
      .replace(/\.$/, ""),
  );
};

function GridRow({ label, children }) {
  return (
    <>
      <Box sx={{ typography: "caption", color: "text.secondary", pt: "1px" }}>
        {label}
      </Box>
      <Box sx={{ typography: "body_sm", color: "text.primary", minWidth: 0 }}>
        {children}
      </Box>
    </>
  );
}
GridRow.propTypes = { label: PropTypes.string, children: PropTypes.node };

/* A quiet line under the groups: a limit, grading, or what's ready. */
function NoteLine({ dot, label, children, dim }) {
  return (
    <Stack
      direction="row"
      spacing={1}
      alignItems="center"
      sx={{ ...lineSx, opacity: dim ? 0.5 : 1 }}
    >
      <StatusDot status={dot.dot} size={6} hollow={!!dot.hollow} />
      {label && (
        <Typography
          noWrap
          sx={{ typography: "body_sm", color: "text.primary", flexShrink: 0 }}
        >
          {label}
        </Typography>
      )}
      <Typography
        noWrap={!!label}
        sx={{ typography: "s3", color: "text.tertiary", minWidth: 0 }}
      >
        {children}
      </Typography>
    </Stack>
  );
}
NoteLine.propTypes = {
  dot: PropTypes.object.isRequired,
  label: PropTypes.string,
  children: PropTypes.node,
  dim: PropTypes.bool,
};

/* One group: its own bordered card, a tinted header and its lines inside. */
function GroupCard({ group, count, lead, action, children }) {
  return (
    <Box
      component="section"
      aria-labelledby={`readiness-group-${group}`}
      sx={{ ...boxSx, overflow: "hidden" }}
    >
      <Stack
        direction="row"
        spacing={1}
        alignItems="center"
        sx={{ bgcolor: "background.neutral", px: 1.5, py: 0.75 }}
      >
        <Box sx={{ width: 18, flexShrink: 0, display: "flex" }}>
          {lead ?? (
            <Iconify
              icon={GROUP_ICON[group]}
              width={16}
              sx={{ color: "text.secondary" }}
            />
          )}
        </Box>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography
            id={`readiness-group-${group}`}
            component="h3"
            sx={{ typography: "label_md" }}
          >
            {COPY.groups[group]}
            <Box
              component="span"
              sx={{ color: "text.secondary", fontWeight: 400 }}
            >
              {` · ${count}`}
            </Box>
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {COPY.groupHints[group]}
          </Typography>
        </Box>
        {action}
      </Stack>
      {children}
    </Box>
  );
}
GroupCard.propTypes = {
  group: PropTypes.oneOf(["needs_you", "builder", "recheck"]).isRequired,
  count: PropTypes.number.isRequired,
  lead: PropTypes.node,
  action: PropTypes.node,
  children: PropTypes.node,
};

export default function ReadyToRun({
  report,
  scenarios,
  evalCount,
  onFix,
  onCheck,
  checking = false,
  /* What a fix made here needs (connection spec, applyRepair(s), release
     checks, rebuild); without it every fix opens the agent. */
  fixKit = null,
  /* Builder fixes go to the environment's builder chat (14 Nov); without
     it they run in the small chat inside this panel. */
  onFixInBuilder = null,
  /* Where the agent runs ("vapi", "bland"…), for the limit lines. */
  provider = null,
  /* { area, key }: a "Fix" elsewhere in the plan (Held back, the scenario
     list) opens that area's line here, scrolls to it and highlights it. */
  focus = null,
  /* The run can't start: the open line's fix is the drawer's one primary
     action, since the footer Run is disabled. */
  runBlocked = false,
  /* Sub-goals as the Scenarios table counts them, for grading coverage. */
  subGoalsOf = undefined,
}) {
  /* undefined = untouched: the first blocker opens on its own, so its fix
     shows without a click. null = the user closed it. */
  const [pickedOpen, setOpenId] = useState(undefined);
  const [flashId, setFlashId] = useState(null);
  useEffect(() => {
    if (!focus?.area) return undefined;
    setOpenId(focus.area);
    setFlashId(focus.area);
    const scroll = setTimeout(() => {
      document
        .querySelector(`[data-testid="ready-line-${focus.area}"]`)
        ?.scrollIntoView({ block: "center", behavior: "smooth" });
    }, 60);
    const fade = setTimeout(() => setFlashId(null), 1600);
    return () => {
      clearTimeout(scroll);
      clearTimeout(fade);
    };
  }, [focus?.key, focus?.area]);
  const [values, setValues] = useState({});
  const [chatJobs, setChatJobs] = useState(null);
  const [fixed, setFixed] = useState([]);
  /* Ticks the user changed, by area; every builder line starts ticked. */
  const [ticks, setTicks] = useState({});
  const navigate = useNavigate();
  const { envId } = useParams();
  const { state: simState } = useSimStore();
  const envName = (
    getEnvironment(envId) ||
    simState?.myEnvironments?.find((e) => e.id === envId)
  )?.name;

  const areas = readinessOf(report, scenarios, evalCount, subGoalsOf);
  const titleOf = (id) => scenarios.find((s) => s.id === id)?.title || null;
  const blockedIds = new Set((report.scope?.blocked || []).map((b) => b.id));
  const kindOf = (a) =>
    a.fixRow ? fixKindOf(a.fixRow, fixKit) || "link" : null;
  const val = report.validation;
  const limitBy = provider
    ? provider.charAt(0).toUpperCase() + provider.slice(1)
    : null;

  /* The open lines, by who fixes them. */
  const lines = [];
  areas.forEach((a) => {
    if (a.id === "grading" || fixed.some((f) => f.id === a.id)) return;
    if (a.status === "blocked") {
      const kind = kindOf(a);
      const blocks = a.affected.filter((id) => blockedIds.has(id));
      lines.push({
        a,
        kind,
        status: "blocked",
        group: BUILDER.includes(kind) ? "builder" : "needs_you",
        reason: firstSentence(a.fixRow?.detail || a.detail),
        count: blocks.length || a.affected.length,
        waitIds: blocks.length ? blocks : a.affected,
      });
    } else if (a.status === "unchecked") {
      const reason = a.staleRow
        ? staleReasonOf(a)
        : a.waits
          ? `Waits on ${/start/i.test(a.fixRow?.blockedBy || "start") ? "starts and replies" : lower(a.fixRow.blockedBy)}`
          : "Not checked yet for these versions";
      lines.push({
        a,
        kind: null,
        status: a.staleRow ? "stale" : "untested",
        group: "recheck",
        reason,
        count: a.affected.length,
        waitIds: a.affected,
      });
    }
  });
  const groups = {
    needs_you: lines.filter((l) => l.group === "needs_you"),
    builder: lines.filter((l) => l.group === "builder"),
    recheck: lines.filter((l) => l.group === "recheck"),
  };
  const blockers = lines.filter((l) => l.status === "blocked").length;
  const firstBlocker = [...groups.needs_you, ...groups.builder][0];
  const openId =
    pickedOpen === undefined ? firstBlocker?.a.id || null : pickedOpen;
  const toggle = (id) => setOpenId(openId === id ? null : id);
  const fixVariant = runBlocked ? "contained" : "outlined";
  /* Purple, like the footer Run it stands in for. */
  const fixColor = runBlocked ? "primary" : "inherit";

  /* Limits of where the agent runs: nothing to fix, said once each. */
  const phraseOf = (a) => {
    const d = String(a.detail || "");
    if (onStop(a)) return "No run of this agent stopped yet";
    if (a.id === "tools" && /^Tools run in your/.test(d))
      return `Tools act in your ${limitBy || "hosting"} account`;
    if (a.id === "reset") return "The agent may remember earlier attempts";
    if (a.id === "cancel" && /still listed a call/.test(d))
      return `On the last stop, ${limitBy || "the host"} didn't confirm every call ended`;
    if (a.id === "cancel" && /cleanup failed/.test(d))
      return "The last stop wasn't confirmed (cleanup failed)";
    return sentenceOf(firstSentence(d));
  };
  const limits = areas.filter(isLimit).map((a) => ({
    id: a.id,
    label: a.label,
    status: onStop(a) ? "untested" : "partial",
    reason: phraseOf(a),
  }));
  const voiceReplies = (report.rows || []).find(
    (r) => r.id === "message" && r.status === "unavailable",
  );
  if (voiceReplies)
    limits.push({
      id: "replies",
      label: voiceReplies.label,
      status: "unavailable",
      reason: firstSentence(voiceReplies.detail),
    });
  const grading = areas.find((a) => a.id === "grading");
  const notGradable =
    grading?.status === "partial" ? grading.affected.length : 0;
  const ready = areas.filter(
    (a) => a.status === "ready" && !(a.id === "grading" && notGradable),
  );

  /* The state of the pair's check, when it says more than the lines. */
  const noteState = checking
    ? "checking"
    : val?.state === "failed"
      ? "failed"
      : val?.state === "timed_out"
        ? "timedOut"
        : val?.state === "unavailable"
          ? "ours"
          : !val && groups.recheck.length
            ? "unchecked"
            : null;
  const stateText = noteState
    ? typeof COPY.states[noteState] === "function"
      ? COPY.states[noteState](val?.reason)
      : COPY.states[noteState]
    : null;
  /* Never checked: what gets checked and the check's time limit, in the
     words the panel had before 30 Nov (Karthik's 45-minute pair check). */
  const toCheck = [
    ...groups.recheck.filter((l) => l.status === "untested" && !l.a.waits),
    ...groups.recheck.filter((l) => l.status === "untested" && l.a.waits),
  ].map((l) => SHORT[l.a.id] || lower(l.a.label));
  const noteText =
    noteState === "unchecked" && toCheck.length
      ? sentenceOf(
          toCheck.length === 1
            ? `${toCheck[0]} gets checked · up to ${PAIR_CHECK_LIMIT_MIN} min`
            : `${toCheck.join(", ")} get checked together · up to ${PAIR_CHECK_LIMIT_MIN} min`,
        )
      : stateText;

  /* Builder fixes go to the builder chat, ticked ones together. */
  const takeable = groups.builder;
  const ticked = (l) => ticks[l.a.id] ?? true;
  const chosen = takeable.filter(ticked);
  const sendToBuilder = (picked) => {
    if (chatJobs || !picked.length) return;
    setOpenId(null);
    const jobs = picked.map((l) => ({
      id: l.a.id,
      label: l.a.label,
      kind: l.kind,
      row: l.a.fixRow,
    }));
    if (onFixInBuilder) {
      onFixInBuilder(jobs);
      return;
    }
    setChatJobs(jobs);
  };
  const builderDone = () => {
    const jobs = chatJobs || [];
    const repairs = jobs
      .filter((j) => j.kind === "tools")
      .map((j) => ({ fixId: j.row.fixId }));
    if (repairs.length) fixKit?.applyRepairs?.(repairs);
    if (jobs.some((j) => j.kind === "release")) fixKit?.runReleaseChecks?.();
    if (jobs.some((j) => j.kind === "rebuild")) fixKit?.rebuild?.();
    setFixed((f) => [...f, ...jobs.map((j) => ({ id: j.id, label: j.label }))]);
  };

  /* A change on the agent's own page: a new version of its code, or the
     agent's settings. Back returns to this run plan. */
  const openAgentOf = (l) => {
    if (l.kind === "code" && fixKit?.agent?.key)
      return {
        label: codeFixOf(fixKit.agent).action,
        go: () =>
          navigate(
            connectedAgentPath(agentIdOf(fixKit.agent.key), "versions"),
            {
              state: {
                from: "environment",
                envId,
                envName,
                /* The plan isn't in the URL: back opens it again. */
                back: runPlanHref(envId),
                backLabel: envName
                  ? `Run plan: ${envName}`
                  : "Back to run plan",
              },
            },
          ),
      };
    if (["code", "link"].includes(l.kind) && onFix)
      return { label: COPY.openAgent, go: () => onFix(l.a.fixRow) };
    return null;
  };

  const renderLine = (l) => {
    const { a } = l;
    const r = a.fixRow || {};
    const open = openId === a.id;
    const inBuilder = l.group === "builder";
    const field = l.kind === "field" ? fieldFixOf(r, fixKit) : null;
    const value = values[a.id] ?? field?.value ?? "";
    const agentFix = l.group === "needs_you" ? openAgentOf(l) : null;
    const bodyId = `readiness-fix-${a.id}`;
    const fixText =
      l.kind === "code"
        ? codeFixOf(fixKit?.agent).fix
        : l.kind === "field"
          ? `Add the ${lower(field?.label || "missing value")} on the agent`
          : shortFixLabel(fixLabelOf(r)) ||
            (BUILDER.includes(l.kind) ? builderPromptFor(l.kind, r) : null);
    /* What the check saw, said once: the row's own detail, or the
       check's evidence when the row has none. */
    const saw =
      r.detail ||
      String(r.evidence || "").replace(/^[^:]+:\s*/, "") ||
      a.detail;
    const waits = namesOf(l.waitIds, titleOf);
    return (
      <Box
        key={a.id}
        sx={{
          ...lineSx,
          opacity: checking ? 0.5 : 1,
          transition: "background-color 600ms ease",
          bgcolor: flashId === a.id ? "action.selected" : "transparent",
          "@media (prefers-reduced-motion: reduce)": { transition: "none" },
        }}
        data-testid={`ready-line-${a.id}`}
      >
        <Stack direction="row" spacing={1} alignItems="center">
          {inBuilder && (
            <Box sx={{ width: 18, flexShrink: 0, display: "flex" }}>
              <Checkbox
                size="small"
                checked={ticked(l)}
                disabled={checking || !!chatJobs}
                onChange={(e) =>
                  setTicks((t) => ({ ...t, [a.id]: e.target.checked }))
                }
                inputProps={{ "aria-label": COPY.selectLine(a.label) }}
                sx={{ p: 0 }}
              />
            </Box>
          )}
          <StatusDot
            status={DOT[l.status].dot}
            size={6}
            hollow={!!DOT[l.status].hollow}
          />
          <Typography
            noWrap
            sx={{ typography: "body_sm", color: "text.primary", flexShrink: 0 }}
          >
            {a.label}
          </Typography>
          <Tooltip
            arrow
            placement="top-start"
            title={l.reason && l.reason !== saw ? saw : l.reason}
          >
            <Typography
              noWrap
              sx={{
                typography: "s3",
                color: "text.secondary",
                flex: 1,
                minWidth: 0,
              }}
            >
              {l.reason}
            </Typography>
          </Tooltip>
          {l.count > 0 && (
            <Typography
              noWrap
              sx={{ typography: "s3", color: "text.secondary", flexShrink: 0 }}
            >
              {l.status === "blocked"
                ? COPY.blockedCount(l.count)
                : COPY.affected(l.count)}
            </Typography>
          )}
          {!checking && (
            <IconButton
              size="small"
              onClick={() => toggle(a.id)}
              aria-label={COPY.details(a.label)}
              aria-expanded={open}
              aria-controls={bodyId}
              sx={{ flexShrink: 0, p: 0.25 }}
            >
              <Iconify
                icon="solar:alt-arrow-down-linear"
                width={16}
                sx={{
                  transition: (theme) => theme.transitions.create("transform"),
                  transform: open ? "rotate(180deg)" : "none",
                  "@media (prefers-reduced-motion: reduce)": {
                    transition: "none",
                  },
                }}
              />
            </IconButton>
          )}
        </Stack>
        <Collapse id={bodyId} in={open && !checking} unmountOnExit>
          <Stack spacing={1} sx={{ pt: 1, pl: 2.5 }}>
            {l.group === "recheck" ? (
              <Box sx={gridSx}>
                {COPY.checks[a.id] && (
                  <GridRow label={COPY.grid.checks}>
                    {COPY.checks[a.id]}
                  </GridRow>
                )}
                {val?.at && (
                  <GridRow label={COPY.grid.lastCheck}>{ago(val.at)}</GridRow>
                )}
                <GridRow label={COPY.grid.why}>
                  {l.reason}
                  {waits && (
                    <Box sx={{ color: "text.secondary", pt: 0.5 }}>
                      {`Affects ${waits}`}
                    </Box>
                  )}
                </GridRow>
              </Box>
            ) : (
              <Box sx={gridSx}>
                {saw && <GridRow label={COPY.grid.saw}>{saw}</GridRow>}
                {fixText && <GridRow label={COPY.grid.fix}>{fixText}</GridRow>}
                {r.fix?.would && (
                  <GridRow label={COPY.grid.would}>{r.fix.would}</GridRow>
                )}
                {waits && <GridRow label={COPY.grid.waits}>{waits}</GridRow>}
              </Box>
            )}
            {field && (
              <Stack spacing={0.75}>
                <Stack direction="row" spacing={1} alignItems="center">
                  <Typography
                    sx={{
                      typography: "s3",
                      color: "text.secondary",
                      width: 96,
                      flexShrink: 0,
                    }}
                  >
                    {field.label}
                  </Typography>
                  <Tooltip
                    arrow
                    placement="top-start"
                    title={r.suggestion?.why || ""}
                  >
                    <TextField
                      size="small"
                      placeholder={field.label}
                      inputProps={{ "aria-label": field.label }}
                      value={value}
                      onChange={(e) =>
                        setValues((v) => ({ ...v, [a.id]: e.target.value }))
                      }
                      sx={{
                        flex: 1,
                        "& input": { typography: "body_sm", py: 0.625 },
                      }}
                    />
                  </Tooltip>
                </Stack>
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {COPY.fieldNote}
                </Typography>
                <Box>
                  <Button
                    size="small"
                    variant={fixVariant}
                    color={fixColor}
                    disabled={!String(value).trim() || checking}
                    onClick={() => {
                      fixKit.applyRepair(r.fixId, String(value));
                      setOpenId(null);
                    }}
                  >
                    {COPY.saveAndRecheck}
                  </Button>
                </Box>
              </Stack>
            )}
            {inBuilder && (
              <Box>
                <Typography
                  sx={{ typography: "s3", color: "text.secondary", mb: 0.5 }}
                >
                  {COPY.sendsToChat}
                </Typography>
                <Typography
                  sx={{
                    typography: "body_sm",
                    color: "text.primary",
                    bgcolor: "background.neutral",
                    borderRadius: 1,
                    px: 1.25,
                    py: 1,
                  }}
                >
                  {builderPromptFor(l.kind, r)}
                </Typography>
              </Box>
            )}
            {inBuilder && (
              <Box>
                <Button
                  size="small"
                  variant={fixVariant}
                  color={fixColor}
                  disabled={checking || !!chatJobs}
                  onClick={() => sendToBuilder([l])}
                >
                  {COPY.fixOne}
                </Button>
              </Box>
            )}
            {(agentFix || (l.group === "needs_you" && !field && onCheck)) && (
              <Stack direction="row" spacing={1}>
                {agentFix && (
                  <Button
                    size="small"
                    variant={fixVariant}
                    color={fixColor}
                    onClick={agentFix.go}
                  >
                    {agentFix.label}
                  </Button>
                )}
                {!field && onCheck && (
                  <Button
                    size="small"
                    variant={agentFix ? "outlined" : fixVariant}
                    color={agentFix ? "inherit" : fixColor}
                    disabled={checking}
                    onClick={onCheck}
                  >
                    {COPY.recheckPair}
                  </Button>
                )}
              </Stack>
            )}
          </Stack>
        </Collapse>
      </Box>
    );
  };

  const anyGroup =
    lines.length > 0 || fixed.length > 0 || (chatJobs && chatJobs.length);

  return (
    <Box data-testid="ready-to-run" sx={boxSx}>
      <Stack
        direction="row"
        spacing={1}
        alignItems="center"
        sx={{ px: 1.5, py: 1 }}
      >
        <Typography
          noWrap
          sx={{ typography: "title_xs", flex: 1, minWidth: 0 }}
        >
          <Box component="span">{COPY.title}</Box>
          <Box
            component="span"
            sx={{ color: "text.secondary", fontWeight: 400 }}
          >
            {` · ${checking ? COPY.checkingPair : COPY.blockers(blockers)}`}
          </Box>
        </Typography>
        {onCheck && (
          <Button
            size="small"
            variant="outlined"
            disabled={checking}
            onClick={onCheck}
            sx={{ py: 0, flexShrink: 0 }}
          >
            {checking ? COPY.checking : COPY.recheck}
          </Button>
        )}
      </Stack>

      {noteText && (
        <Stack direction="row" spacing={0.75} alignItems="center" sx={lineSx}>
          <StatusDot
            status={NOTE_DOT[noteState].dot}
            size={6}
            hollow={!!NOTE_DOT[noteState].hollow}
            live={NOTE_DOT[noteState].live}
          />
          <Typography
            aria-live="polite"
            sx={{ typography: "s3", color: "text.secondary" }}
          >
            {noteText}
          </Typography>
        </Stack>
      )}

      {anyGroup && (
        <Stack
          spacing={1}
          sx={{
            px: 1.5,
            py: 1.25,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          {groups.needs_you.length > 0 && (
            <GroupCard group="needs_you" count={groups.needs_you.length}>
              {groups.needs_you.map(renderLine)}
            </GroupCard>
          )}
          {(groups.builder.length > 0 || fixed.length > 0 || chatJobs) && (
            <GroupCard
              group="builder"
              count={groups.builder.length + fixed.length}
              lead={
                takeable.length > 0 ? (
                  <Checkbox
                    size="small"
                    checked={chosen.length === takeable.length}
                    indeterminate={
                      chosen.length > 0 && chosen.length < takeable.length
                    }
                    disabled={checking || !!chatJobs}
                    onChange={(e) =>
                      setTicks((t) => ({
                        ...t,
                        ...Object.fromEntries(
                          takeable.map((l) => [l.a.id, e.target.checked]),
                        ),
                      }))
                    }
                    inputProps={{ "aria-label": COPY.selectAll }}
                    sx={{ p: 0 }}
                  />
                ) : null
              }
              action={
                takeable.length > 0 ? (
                  <Button
                    size="small"
                    variant="outlined"
                    disabled={!chosen.length || checking || !!chatJobs}
                    onClick={() => sendToBuilder(chosen)}
                    sx={{ py: 0.25, flexShrink: 0 }}
                  >
                    {COPY.sendSelected}
                  </Button>
                ) : null
              }
            >
              {groups.builder.map(renderLine)}
              {fixed.map((f) => (
                <Stack
                  key={`fixed-${f.id}`}
                  direction="row"
                  spacing={1}
                  alignItems="center"
                  sx={lineSx}
                >
                  <Box sx={{ width: 18, flexShrink: 0 }} />
                  <StatusDot status="passed" size={6} />
                  <Typography
                    noWrap
                    sx={{ typography: "body_sm", flex: 1, minWidth: 0 }}
                  >
                    {f.label}
                  </Typography>
                  <Typography
                    sx={{
                      typography: "s3",
                      color: "success.main",
                      fontWeight: 500,
                    }}
                  >
                    {COPY.fixed}
                  </Typography>
                </Stack>
              ))}
              {chatJobs && (
                <Box sx={{ borderTop: "1px solid", borderColor: "divider" }}>
                  <BuilderFixChat
                    jobs={chatJobs}
                    onDone={builderDone}
                    onClose={() => setChatJobs(null)}
                  />
                </Box>
              )}
            </GroupCard>
          )}
          {groups.recheck.length > 0 && (
            <GroupCard
              group="recheck"
              count={groups.recheck.length}
              action={
                onCheck ? (
                  <Button
                    size="small"
                    variant="outlined"
                    disabled={checking}
                    onClick={onCheck}
                    sx={{ py: 0.25, flexShrink: 0 }}
                  >
                    {checking ? COPY.checking : COPY.recheck}
                  </Button>
                ) : null
              }
            >
              {groups.recheck.map(renderLine)}
            </GroupCard>
          )}
        </Stack>
      )}

      {limits.map((l) => (
        <NoteLine
          key={`limit-${l.id}`}
          dot={DOT[l.status]}
          label={`${l.label}: ${STATUS_WORD[l.status]}`}
          dim={checking}
        >
          {l.reason}
        </NoteLine>
      ))}
      {notGradable > 0 && (
        <NoteLine dot={DOT.partial} label={grading.label} dim={checking}>
          {COPY.notGradable(notGradable)}
        </NoteLine>
      )}
      {ready.length > 0 && (
        <NoteLine dot={DOT.supported} dim={checking}>
          {COPY.moreReady(
            ready.map((a) => a.label),
            lines.length === 0 && limits.length === 0 && !notGradable,
          )}
        </NoteLine>
      )}
    </Box>
  );
}
ReadyToRun.propTypes = {
  report: PropTypes.object.isRequired,
  scenarios: PropTypes.array.isRequired,
  evalCount: PropTypes.number,
  onFix: PropTypes.func,
  onCheck: PropTypes.func,
  checking: PropTypes.bool,
  fixKit: PropTypes.object,
  onFixInBuilder: PropTypes.func,
  provider: PropTypes.string,
  focus: PropTypes.object,
  runBlocked: PropTypes.bool,
  subGoalsOf: PropTypes.func,
};
