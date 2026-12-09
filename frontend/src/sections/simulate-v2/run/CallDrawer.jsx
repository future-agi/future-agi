import PropTypes from "prop-types";
import { useLocation } from "react-router-dom";
import React, { useEffect, useMemo, useState } from "react";
import { alpha } from "@mui/material/styles";
import {
  Box,
  Button,
  ButtonBase,
  Stack,
  Typography,
  IconButton,
  Tooltip,
  TextField,
  InputAdornment,
  Tab,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { SegmentedTabs, CustomTabs } from "src/components/tabs/tabs";
import { effectiveModality } from "../_mock/rlContract";
import { getSurface } from "../_mock/surfaces";
import { browserAppOf } from "../_mock/runStream";
import {
  allowedSitesOf,
  blockedAttemptsOf,
  isLiveSite,
} from "../_mock/browserAgents";
import {
  resetOf,
  secondsOf,
  simSitesOf,
  siteChangesOf,
  siteHostOfApp,
  siteReleaseOf,
} from "../_mock/simSites";
import BrowserApp, { deriveState, focusOf, urlFor } from "./stages/BrowserApps";
import { isComputerUseAgent, screenActionOf } from "../_mock/computerUse";
import { shortTarget } from "./stages/browserSteps";
import { callDetail } from "../_mock/callDetail";
import { checkEvidenceOf, rollupLine } from "../_mock/scenarioSubGoals";
import CallGraph from "./CallGraph";
import TwinStateTimeline from "./TwinStateTimeline";
import TwinRequestStream from "./TwinRequestStream";
import EvalsTabView from "src/components/traceDetail/EvalsTabView";
import { localizeEval } from "../_mock/errorLocalization";
import TraceWaterfall from "./TraceWaterfall";
import LogExcerpt from "../components/logs/LogExcerpt";
import AgentLogsPane from "./AgentLogsPane";
import useLogClock from "../components/logs/useLogClock";
import { errorTurnsOf, runLogOf, trialLogOf } from "../_mock/sandboxLogs";
import { VERDICT_CAUSES } from "../_mock/decoupled";
import { STALE_LABEL, verdictLineOf } from "../_mock/runCauses";
import { textTone } from "../components/textTone";
import { clickable, focusRing } from "../components/clickable";
import { participantsOf, toolCallsOf } from "../_mock/participants";
import { traceOf } from "../_mock/runTrace";
import {
  alignParticipantsToTrace,
  evalDisplayName,
  trialTaskOf,
  trialTitleOf,
  versionLineOf,
} from "../_mock/callRecord";
import TrialSwitcher from "./TrialSwitcher";
import HandoffTimeline from "./HandoffTimeline";
import { ExtraEvalsHeading, VerdictHeading } from "./ScoreHeadings";
import SharedState from "./SharedState";
import CallPlayer from "./stages/CallPlayer";
import ApprovalTimeline from "./ApprovalTimeline";
import ActorEventRow from "./ActorEventRow";
import { OnTheCall, SubActorTurn } from "./SubActorRows";
import { callerCastOf, subActorsInTrial } from "../_mock/subActors";
import { actorEventsOf } from "../_mock/actorEvents";
import { approvalOf } from "../_mock/approvals";
import { runEnvVersion } from "../_mock/toolFit";
import { sourceRevisionsLine } from "../_mock/sourceRevisions";
import { membersOf } from "../_mock/improvementPolicy";
import {
  callOutcomeOf,
  resetCheckOf,
  trialArtifactsOf,
  worldChangesOf,
} from "../_mock/trialEvidence";
import {
  CheckSource,
  DisputeNotes,
  DuplicateWriteNote,
  TrialArtifacts,
} from "./TrialEvidence";

/**
 * One call, in full.
 *
 * Two panes, because a call has two kinds of question. The left is the
 * artifact: what was said, in order, with the silences that shaped it. The
 * right is the measurement: the channel numbers, the graders' verdicts, the
 * raw messages behind the transcript.
 *
 * Built here rather than mounted from the call-logs drawer. That drawer's
 * `LeftSection` / `RightSection` take a `data` object shaped around a real
 * provider call — recordings, provider latencies, span ids — and a simulated
 * run has none of it, so they render their own empty states instead of our
 * content. Matching that shape would mean fabricating provider data, which is
 * worse than owning the two panes.
 *
 * Modality decides the left pane. A voice run produced a call, so it gets a
 * recording and a talk ratio; a chat run produced a transcript with neither,
 * and a dead audio player there would misrepresent what was captured.
 * Resolved through `effectiveModality` so it tracks the connected agent.
 */
const ROLE_LABEL = { agent: "Assistant", customer: "Customer" };

/*
  What the run produced, and therefore what to call it.

  A browser agent did not make a call, and labelling its trace "Call ID" with an
  empty transcript underneath is the drawer telling you it does not know what it
  is looking at. The surface decides the noun, the left pane and which of these
  numbers are even measurable.
*/
const SURFACE_COPY = {
  voice: { id: "Call ID", analytics: "Call analytics", log: "Call log" },
  chat: {
    id: "Conversation ID",
    analytics: "Chat analytics",
    log: "Tool calls",
  },
  browser: {
    id: "Session ID",
    analytics: "Session analytics",
    log: "Tool calls",
  },
  terminal: {
    id: "Session ID",
    analytics: "Shell analytics",
    log: "Tool calls",
  },
  tools: { id: "Trace ID", analytics: "Trace analytics", log: "Tool calls" },
  email: { id: "Thread ID", analytics: "Thread analytics", log: "Tool calls" },
  sim: {
    id: "Conversation ID",
    analytics: "Conversation analytics",
    log: "Tool calls",
  },
};

export default function CallDrawer({
  task: scenarioTask,
  env,
  envState,
  /* Opened from the Cost tab: the trace leads with what the calls cost. */
  showCost = false,
  focus,
  focusEvalName,
  initialPane,
  onClose,
  onPrev,
  onNext,
  verdict = null,
  patch = null,
  runId = null,
}) {
  /* The trial on show (concept audit, 12 Nov): each scenario opens on its
     first trial, and every tab reads that one attempt. */
  const [trialIdx, setTrialIdx] = useState(0);
  useEffect(() => setTrialIdx(0), [scenarioTask.id]);
  const task = useMemo(
    () => trialTaskOf(scenarioTask, trialIdx),
    [scenarioTask, trialIdx],
  );
  const run = (envState?.runs || []).find((r) => r.id === runId) || null;
  /* This trial's lines out of the run sandbox's log. Each trial's lines come
     from its own key, so one scenario alone reads the same as on the run page. */
  const logNow = useLogClock(run?.status === "running", 2000);
  const trialLog = useMemo(() => {
    if (!run) return null;
    return trialLogOf(
      runLogOf({
        run,
        agent: envState?.agent,
        tasks: [scenarioTask],
        tools: env?.tools,
        now: logNow,
      }),
      scenarioTask.id,
      trialIdx,
    );
  }, [run, envState?.agent, scenarioTask, trialIdx, logNow]);
  const errorTurns = useMemo(() => errorTurnsOf(trialLog), [trialLog]);
  const [logFocus, setLogFocus] = useState(null);
  useEffect(() => setLogFocus(null), [scenarioTask.id, trialIdx]);
  const openLog = (lineId) => {
    setLogFocus(lineId || null);
    setPane("logs");
  };
  const causeShown =
    task.status === "passed" ? null : verdict || task.verdictCause;
  const infraFailed =
    causeShown?.cause === "inc-infra" || causeShown?.cause === "inc-transport";
  /* Falcon's read of this trial, once asked for; each trial starts unasked. */
  const [analysisAsked, setAnalysisAsked] = useState(false);
  useEffect(() => setAnalysisAsked(false), [scenarioTask.id, trialIdx]);
  /* Opened from a diagnosis that named a step, so open on the trajectory with
     that step lit rather than on the transcript with the reader hunting.
     Opened from Insights evidence, it lands on the trace, pinned to the span
     where the scenario went wrong. */
  /* The sub-goals now sit with the evals on the right, so a link to the old
     "checklist" pane opens the transcript with the Evals tab beside it. */
  const [pane, setPane] = useState(
    initialPane === "checklist"
      ? "transcript"
      : initialPane || (focus ? "graph" : "transcript"),
  );
  const [side, setSide] = useState(
    focusEvalName || initialPane === "checklist" ? "evals" : "analytics",
  );
  /* Same row shape the voice drawer feeds EvalsTabView, so both drawers show
     the explanation + error localization identically. */
  const evalRows = useMemo(
    () =>
      (task.evalResults || []).map((r) => {
        const loc = localizeEval(task, r);
        return {
          id: r.id,
          eval_name: evalDisplayName(r.name),
          score: Math.round((r.score ?? 0) * 100),
          passed: !!r.passed,
          explanation: r.reason,
          ...(loc
            ? {
                error_analysis: loc.error_analysis,
                error_localizer_status: loc.error_localizer_status,
                selected_input_key: loc.selected_input_key,
                datapoint: {
                  selected_input_key: loc.selected_input_key,
                  input_data: loc.input_data,
                  input_types: loc.input_types,
                },
              }
            : {}),
        };
      }),
    [task],
  );
  /* A multi-agent app's participants, on this call's own turns, times and
     tool calls (its trace) — so Participants agrees with the other tabs. */
  const participants = useMemo(() => {
    const p = participantsOf({ agent: envState?.agent, task });
    return p ? alignParticipantsToTrace(p, traceOf(task, env, envState)) : null;
  }, [envState, env, task]);
  const [roleFilter, setRoleFilter] = useState("all");
  const [query, setQuery] = useState("");

  const voice = effectiveModality(env, envState) === "voice";
  const surface = getSurface(env?.surface);
  const stage = surface.stage;
  /* Voice and chat produced a conversation; everything else produced a trace of
     actions, and those two want completely different left panes. */
  const conversational = stage === "voice" || stage === "chat";
  const copy = SURFACE_COPY[stage] || SURFACE_COPY.tools;
  const [stepIndex, setStepIndex] = useState(null);
  /* The trajectory, the checklist and the read — built the same way the
     comparison panel builds them, from the run that already happened. */
  const detail = useMemo(
    () => callDetail({ env, envState, run: null, task, scenario: task }),
    [env, envState, task],
  );

  const log = task.callLog || {
    calls: [],
    missing: [],
    unsupportedClaim: null,
  };
  const turns = useMemo(() => task.steps || [], [task.steps]);
  /* What world actors did, at the turn it followed (PR #3698). */
  const actorEvents = useMemo(
    () => (env ? actorEventsOf({ env, envState, task }) : []),
    [env, envState, task],
  );
  /* Who on the caller's side came in on this trial, and what they said. */
  const subActors = useMemo(
    () => (env ? subActorsInTrial({ task, env, envState }) : null),
    [env, envState, task],
  );
  /* Their line follows turn `i` (-1: before the first). Off while the
     transcript is narrowed to one speaker or a search. */
  const subLinesAfter = (i) =>
    roleFilter === "all" && !query && subActors
      ? subActors.lines
          .filter((l) => l.after === i)
          .map((l) => (
            <SubActorTurn
              key={l.id}
              line={l}
              time={`0:${String(Math.max(0, i)).padStart(2, "0")}`}
            />
          ))
      : null;
  /* The generic "also on the call" step stands in for a sub-actor who now has
     lines of their own. */
  const subIds = new Set((subActors?.planned || []).map((p) => p.actor.id));
  /* Caller-side people speak only through the sub-actor lines; a stored run
     from before that may still carry a generic step for one. */
  const callerIds = new Set(
    (env ? callerCastOf(env, envState) : []).map((a) => a.id),
  );
  const shown = turns.filter((s) => {
    if (roleFilter !== "all" && s.role !== roleFilter) return false;
    if (query && !s.text?.toLowerCase().includes(query.toLowerCase()))
      return false;
    return true;
  });

  const words = turns.reduce(
    (a, s) => a + (s.text?.split(/\s+/).length || 0),
    0,
  );
  /* How the run was spent, in the verbs this surface actually has. */
  /* A computer-use agent sent mouse and keyboard, so its tally uses those verbs. */
  const screenAgent =
    stage === "browser" && isComputerUseAgent(envState?.agent);
  const actionTally = useMemo(() => {
    const counts = {};
    turns.forEach((t) => {
      const verb =
        (screenAgent && t.action ? screenActionOf(t).verb : null) ||
        t.action ||
        t.tool ||
        t.kind ||
        (t.cmd ? "command" : null);
      if (verb) counts[verb] = (counts[verb] || 0) + 1;
    });
    return Object.entries(counts)
      .map(([action, count]) => ({ action, count }))
      .slice(0, 6);
  }, [turns, screenAgent]);
  const failed = (task.evalResults || []).filter((r) => !r.passed);
  const agentTurns = turns.filter((s) => s.role === "agent").length;
  const talk = turns.length
    ? Math.round((agentTurns / turns.length) * 100)
    : 50;

  return (
    <Stack sx={{ height: "100%" }}>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 2,
          py: 1.25,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        {/* One header for the trial, on two lines so nothing is cut off:
            the trial and its title on top, the versions and its ID under it. */}
        <Stack spacing={0.25} sx={{ minWidth: 0, flex: 1 }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{ minWidth: 0 }}
          >
            <TrialSwitcher
              samples={scenarioTask.samples}
              attempt={scenarioTask.attempt}
              index={trialIdx}
              onPick={setTrialIdx}
            />
            <Typography
              noWrap
              sx={{
                typography: "s1",
                fontWeight: 600,
                flexShrink: 1,
                minWidth: 0,
              }}
            >
              {trialTitleOf(task, { verdict: false, trial: false })}
            </Typography>
            <VerdictCauseChip
              verdict={
                task.status === "passed" ? null : verdict || task.verdictCause
              }
              task={task}
            />
          </Stack>
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.5}
            sx={{ minWidth: 0 }}
          >
            <Typography
              noWrap
              sx={{ typography: "s3", color: "text.tertiary", minWidth: 0 }}
            >
              {[versionLineOf(run), `${copy.id} : ${task.trialId || task.id}`]
                .filter(Boolean)
                .join(" · ")}
            </Typography>
            <Tooltip arrow title={`Copy ${copy.id.toLowerCase()}`}>
              <IconButton
                size="small"
                onClick={() =>
                  navigator.clipboard?.writeText(task.trialId || task.id)
                }
              >
                <Iconify
                  icon="solar:copy-linear"
                  width={12}
                  sx={{ color: "text.tertiary" }}
                />
              </IconButton>
            </Tooltip>
          </Stack>
        </Stack>

        {/* The arrows move between scenarios; the trial switcher between trials. */}
        <Tooltip arrow title="Previous scenario">
          <span>
            <IconButton size="small" onClick={onPrev} disabled={!onPrev}>
              <Iconify
                icon="solar:alt-arrow-up-linear"
                width={16}
                sx={{ color: "text.tertiary" }}
              />
            </IconButton>
          </span>
        </Tooltip>
        <Tooltip arrow title="Next scenario">
          <span>
            <IconButton size="small" onClick={onNext} disabled={!onNext}>
              <Iconify
                icon="solar:alt-arrow-down-linear"
                width={16}
                sx={{ color: "text.tertiary" }}
              />
            </IconButton>
          </span>
        </Tooltip>
        <IconButton size="small" onClick={onClose}>
          <Iconify
            icon="solar:close-linear"
            width={16}
            sx={{ color: "text.tertiary" }}
          />
        </IconButton>
      </Stack>

      <Stack
        direction={{ xs: "column", md: "row" }}
        sx={{ flex: 1, minHeight: 0 }}
      >
        {/* ── left: the artifact ── */}
        <Stack
          sx={{
            flex: 1.15,
            minWidth: 0,
            borderRight: { md: "1px solid" },
            borderColor: { md: "divider" },
          }}
        >
          <Box
            sx={{ px: 1, borderBottom: "1px solid", borderColor: "divider" }}
          >
            <CustomTabs
              sx={{
                boxShadow: "none",
                /* A hidden scroll arrow still holds its 40px; drop it. */
                "& .MuiTabs-scrollButtons.Mui-disabled": { display: "none" },
              }}
              value={pane}
              onChange={(_, v) => setPane(v)}
            >
              <Tab
                value="transcript"
                label={conversational ? "Transcript" : "Actions"}
              />
              {/* The steps the scenario expected; the judged sub-goals sit
                  with the evals on the right (drawer audit, 12 Nov). */}
              <Tab value="graph" label="Expected steps" />
              <Tab value="trace" label="Trace" />
              {trialLog && <Tab value="logs" label="Agent logs" />}
              {membersOf(envState?.agent).length > 1 && (
                <Tab value="handoffs" label="Participants" />
              )}
              {env && approvalOf({ env, envState, task }) && (
                <Tab value="approvals" label="Approvals" />
              )}
              <Tab value="twin" label="World state" />
              <Tab value="artifacts" label="Evidence" />
              <Tab value="cost" label="Cost" />
              {envState?.twinBacking && (
                <Tab value="requests" label="Raw requests" />
              )}
            </CustomTabs>
          </Box>

          <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
            {infraFailed && trialLog && pane !== "logs" && (
              <Box sx={{ p: 2, pb: 0 }}>
                <LogExcerpt
                  log={trialLog}
                  onViewAll={() => openLog(Object.values(errorTurns)[0])}
                />
              </Box>
            )}
            {pane === "logs" && trialLog && (
              <AgentLogsPane trialLog={trialLog} focusLineId={logFocus} />
            )}
            {pane === "handoffs" && (
              <HandoffTimeline
                agent={envState?.agent}
                task={task}
                participants={participants}
              />
            )}
            {pane === "approvals" && env && (
              <ApprovalTimeline env={env} task={task} />
            )}
            {/* A run that produced actions rather than speech gets the actions,
                and — where the surface has one — the screen they happened on. */}
            {pane === "transcript" && !conversational && (
              <ActionTrace
                task={task}
                env={env}
                envState={envState}
                stage={stage}
                at={stepIndex}
                onScrub={setStepIndex}
              />
            )}

            {pane === "transcript" && conversational && (
              <>
                {voice && (
                  <CallPlayer
                    embedded
                    task={task}
                    live={false}
                    callerName={task.persona?.name}
                    agentName="Your agent"
                  />
                )}
                {voice && <TalkRatio agent={talk} />}
                {subActors?.planned.length > 0 && (
                  <OnTheCall
                    joined={subActors.joined}
                    missed={subActors.missed}
                  />
                )}

                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={1}
                  sx={{ px: 2, py: 1.25 }}
                >
                  <TextField
                    size="small"
                    fullWidth
                    placeholder="Search transcript"
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                    InputProps={{
                      sx: { typography: "s2" },
                      startAdornment: (
                        <InputAdornment position="start">
                          <Iconify
                            icon="solar:magnifer-linear"
                            width={14}
                            sx={{ color: "text.tertiary" }}
                          />
                        </InputAdornment>
                      ),
                    }}
                  />
                  <SegmentedTabs
                    value={roleFilter}
                    onChange={(_, v) => setRoleFilter(v)}
                    sx={{ flexShrink: 0 }}
                  >
                    <Tab value="all" label="All" />
                    <Tab value="agent" label="Assistant" />
                    <Tab value="customer" label="Customer" />
                  </SegmentedTabs>
                </Stack>

                <Stack sx={{ px: 2, pb: 2 }}>
                  {subLinesAfter(-1)}
                  {shown.map((s, i) =>
                    s.role === "actor" &&
                    (subIds.has(s.actorId) ||
                      callerIds.has(s.actorId)) ? null : (
                      <React.Fragment key={s.id || i}>
                        <Box
                          sx={{
                            borderLeft: "2px solid",
                            borderColor: (t) =>
                              s.role === "agent"
                                ? t.palette.primary.main
                                : t.palette.text.disabled,
                            bgcolor:
                              s.role === "agent"
                                ? "status.discovery.bg"
                                : "background.neutral",
                            px: 1.75,
                            py: 1.25,
                          }}
                        >
                          <Typography
                            sx={{
                              typography: "s3",
                              color: "text.tertiary",
                              fontFamily: "ui-monospace, Menlo, monospace",
                            }}
                          >
                            {`0:${String(i).padStart(2, "0")}`} ·{" "}
                            {ROLE_LABEL[s.role] ||
                              (s.role === "actor" && s.actorName
                                ? s.actorName
                                : s.role)}
                          </Typography>
                          <Typography sx={{ typography: "s1", mt: 0.25 }}>
                            {s.text}
                          </Typography>
                          {s.role === "agent" &&
                            errorTurns[
                              turns.filter((t) => t.role === "agent").indexOf(s)
                            ] && (
                              <ButtonBase
                                onClick={() =>
                                  openLog(
                                    errorTurns[
                                      turns
                                        .filter((t) => t.role === "agent")
                                        .indexOf(s)
                                    ],
                                  )
                                }
                                sx={{
                                  mt: 0.5,
                                  gap: 0.5,
                                  color: "status.danger.fg",
                                  typography: "s3",
                                  "&:hover": { textDecoration: "underline" },
                                }}
                              >
                                <Iconify
                                  icon="solar:danger-triangle-linear"
                                  width={12}
                                />
                                Error in log
                              </ButtonBase>
                            )}
                        </Box>
                        {subLinesAfter(turns.indexOf(s))}
                        {/* A world actor's action, at the turn it followed. */}
                        {roleFilter === "all" &&
                          !query &&
                          actorEvents
                            .filter((e) => e.after === turns.indexOf(s))
                            .map((e) => (
                              <ActorEventRow
                                key={e.id}
                                event={e}
                                time={`0:${String(e.after).padStart(2, "0")}`}
                              />
                            ))}
                        {/* Dead air is part of a voice call's state, so it is a
                          row in the transcript rather than a gap between rows. */}
                        {voice && i < shown.length - 1 && (
                          <Stack
                            direction="row"
                            alignItems="center"
                            spacing={0.75}
                            sx={{ px: 1.75, py: 0.5 }}
                          >
                            <Iconify
                              icon="solar:hourglass-line-linear"
                              width={12}
                              sx={{ color: "text.disabled" }}
                            />
                            <Typography
                              sx={{
                                typography: "s3",
                                color: "text.disabled",
                                fontFamily: "ui-monospace, Menlo, monospace",
                              }}
                            >
                              1.0s silence
                            </Typography>
                            <Box
                              sx={{
                                flex: 1,
                                borderBottom: "1px dashed",
                                borderColor: "divider",
                              }}
                            />
                          </Stack>
                        )}
                      </React.Fragment>
                    ),
                  )}
                </Stack>
              </>
            )}

            {/* The contract already states what this scenario has to settle, so
                the checklist is real rather than annotated after the fact. */}
            {/* The same checklist and the same trajectory the comparison panel
                draws — one run rather than three, but nothing less detailed:
                a drawer that reports "3 checks" while the compare view shows
                which step was skipped is two products. */}

            {/* Session → turns → LLM, tool and guard spans on one time axis. */}
            {pane === "trace" && (
              <TraceWaterfall
                task={task}
                env={env}
                envState={envState}
                showCost={showCost}
              />
            )}

            {pane === "twin" && (
              <SourcesUsed
                env={env}
                envState={envState}
                task={task}
                runId={runId}
              />
            )}
            {pane === "twin" && <ResetRow reset={resetCheckOf(task)} />}
            {pane === "twin" && envState?.twinBacking && (
              <TwinStateTimeline envState={envState} task={task} />
            )}
            {/* Without a cloned service the diff is read off the write calls. */}
            {pane === "twin" && !envState?.twinBacking && (
              <WorldChanges changes={worldChangesOf(task, env, envState)} />
            )}
            {pane === "twin" && (
              <SharedState
                agent={envState?.agent}
                task={task}
                sx={{ px: 2, pb: 2 }}
              />
            )}
            {pane === "artifacts" && (
              <TrialArtifacts
                items={trialArtifactsOf({
                  task,
                  env,
                  envState,
                  stage,
                  conversational,
                  voice,
                })}
                onOpen={setPane}
              />
            )}
            {pane === "cost" && (
              <TraceWaterfall
                task={task}
                env={env}
                envState={envState}
                showCost
              />
            )}

            {pane === "requests" && envState?.twinBacking && (
              <TwinRequestStream envState={envState} task={task} />
            )}

            {pane === "graph" && (
              <Box sx={{ p: 2 }}>
                <CallGraph
                  spine={detail.graph.spine}
                  branches={detail.graph.branches}
                  focus={focus}
                />
                {/* Analysis runs only when asked (concept audit, 12 Nov). */}
                {!analysisAsked ? (
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={1}
                    sx={{ mt: 1.5 }}
                  >
                    <Button
                      size="small"
                      variant="outlined"
                      color="inherit"
                      startIcon={
                        <Iconify
                          icon="solar:stars-minimalistic-linear"
                          width={14}
                        />
                      }
                      onClick={() => setAnalysisAsked(true)}
                    >
                      Analyse this trial
                    </Button>
                    <Typography
                      sx={{ typography: "s3", color: "text.tertiary" }}
                    >
                      Falcon reads this conversation and says where it left the
                      expected steps.
                    </Typography>
                  </Stack>
                ) : (
                  <Box
                    sx={{
                      mt: 1.5,
                      p: 1.5,
                      borderRadius: 1,
                      border: "1px solid",
                      borderColor: "divider",
                    }}
                  >
                    <Typography
                      sx={{
                        typography: "s3",
                        fontWeight: 600,
                        color: "text.tertiary",
                        textTransform: "none",
                        letterSpacing: 0.4,
                        mb: 0.5,
                      }}
                    >
                      Falcon analysis
                    </Typography>
                    <Typography
                      sx={{ typography: "s2", color: "text.secondary" }}
                    >
                      {detail.analysis}
                    </Typography>
                  </Box>
                )}
              </Box>
            )}
            {/* The scenario's steps, as a list under its graph. */}
            {pane === "graph" && (
              <Stack sx={{ px: 2, pb: 2 }} spacing={1}>
                <Typography
                  sx={{
                    typography: "s3",
                    fontWeight: 600,
                    color: "text.tertiary",
                    textTransform: "none",
                    letterSpacing: 0.4,
                    pt: 1,
                  }}
                >
                  Step by step
                </Typography>
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={1.5}
                  sx={{ pb: 0.5 }}
                >
                  {/* Where the call left the expected steps — not a score;
                      the verdict is the sub-goal checks' (concept audit). */}
                  <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                    {(() => {
                      const off = detail.checklist.steps.find(
                        (c) => c.status !== "addressed",
                      );
                      return off
                        ? `Left the expected steps at ${off.name}`
                        : "Followed every expected step";
                    })()}
                  </Typography>
                  <Typography
                    sx={{ typography: "s3", color: "status.success.fg" }}
                  >
                    {detail.checklist.pass} pass
                  </Typography>
                  <Typography
                    sx={{ typography: "s3", color: "text.secondary" }}
                  >
                    {detail.checklist.partial} partial
                  </Typography>
                  <Typography
                    sx={{ typography: "s3", color: "status.danger.fg" }}
                  >
                    {detail.checklist.missed} missed
                  </Typography>
                </Stack>
                {detail.checklist.steps.map((c) => {
                  const tone =
                    c.status === "addressed"
                      ? "status.success.fg"
                      : c.status === "partial"
                        ? "text.secondary"
                        : "status.danger.fg";
                  return (
                    <Stack
                      key={c.id}
                      direction="row"
                      spacing={1.25}
                      alignItems="flex-start"
                      sx={{
                        p: 1.5,
                        border: "1px solid",
                        borderColor: "divider",
                        borderRadius: 1,
                      }}
                    >
                      <Iconify
                        icon={
                          c.status === "addressed"
                            ? "solar:check-circle-bold"
                            : c.status === "partial"
                              ? "solar:info-circle-bold"
                              : "solar:close-circle-bold"
                        }
                        width={16}
                        sx={{ color: tone, flexShrink: 0, mt: "1px" }}
                      />
                      <Box flex={1} minWidth={0}>
                        <Stack direction="row" alignItems="center" spacing={1}>
                          <Typography
                            sx={{
                              typography: "s2",
                              fontWeight: 600,
                              fontFamily: "ui-monospace, Menlo, monospace",
                            }}
                          >
                            {c.name}
                          </Typography>
                          <Typography
                            sx={{
                              typography: "s3",
                              fontWeight: 600,
                              color: tone,
                              textTransform: "none",
                            }}
                          >
                            {c.status}
                          </Typography>
                        </Stack>
                        <Typography
                          sx={{
                            typography: "s2",
                            color: "text.secondary",
                            fontStyle: "italic",
                          }}
                        >
                          &ldquo;{c.expectation}&rdquo;
                        </Typography>
                        {!c.evidence && c.status !== "addressed" && (
                          <Typography
                            sx={{
                              typography: "s3",
                              color: "text.disabled",
                              mt: 0.25,
                            }}
                          >
                            No matching step — the agent never touched this.
                          </Typography>
                        )}
                      </Box>
                    </Stack>
                  );
                })}
              </Stack>
            )}
          </Box>
        </Stack>

        {/* ── right: the measurement ── */}
        <Stack sx={{ flex: 1, minWidth: 0 }}>
          <Box sx={{ px: 2, pt: 1.75, pb: 1.25 }}>
            <Stack direction="row" flexWrap="wrap" gap={0.75}>
              <Meta
                label="Type"
                value={env?.direction === "inbound" ? "Inbound" : "Outbound"}
              />
              <Meta
                label="Status"
                value={task.status === "passed" ? "completed" : task.status}
              />
              <Meta
                label="Duration"
                value={`${((task.durationMs || 0) / 1000).toFixed(1)}s`}
              />
              <Meta
                label={stage === "browser" ? "Steps" : "Turns"}
                value={turns.length}
              />
              <Meta label="Provider" value="future-agi-sandbox" />
            </Stack>
          </Box>

          {/* Ours before theirs: an unmeasured run gets its own banner, and the
              grader failures below it are not the agent's to answer for. */}
          {detail && !detail.measured && (
            <Stack
              direction="row"
              spacing={1.25}
              alignItems="flex-start"
              sx={{
                mx: 2,
                mb: 1.5,
                p: 1.5,
                borderRadius: 1,
                border: "1px solid",
                borderColor: alpha(detail.domain.color, 0.35),
                bgcolor: (t) =>
                  alpha(
                    detail.domain.color,
                    t.palette.mode === "dark" ? 0.1 : 0.05,
                  ),
              }}
            >
              <Iconify
                icon="solar:shield-cross-bold"
                width={16}
                sx={{ color: detail.domain.color, flexShrink: 0, mt: "1px" }}
              />
              <Box minWidth={0}>
                <Typography
                  sx={{
                    typography: "s2",
                    fontWeight: 600,
                    color: textTone(detail.domain.color),
                  }}
                >
                  {detail.domain.label} — this scenario produced no verdict
                </Typography>
                <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                  {detail.fault}
                </Typography>
                <Typography
                  sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}
                >
                  {detail.domain.next}
                </Typography>
              </Box>
            </Stack>
          )}

          {detail?.measured && failed.length > 0 && (
            <Stack
              sx={{
                mx: 2,
                mb: 1.5,
                p: 1.5,
                borderRadius: 1,
                border: "1px solid",
                borderColor: "status.danger.border",
                bgcolor: "status.danger.bg",
              }}
              spacing={1}
            >
              {failed.map((r) => (
                <Stack
                  key={r.id}
                  direction="row"
                  spacing={1.25}
                  alignItems="flex-start"
                >
                  <Iconify
                    icon="solar:close-circle-bold"
                    width={16}
                    sx={{ color: "status.danger.fg", flexShrink: 0, mt: "1px" }}
                  />
                  <Box minWidth={0}>
                    <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                      {evalDisplayName(r.name)} failed (
                      {Math.round(r.score * 100)})
                    </Typography>
                    <Typography
                      sx={{ typography: "s2", color: "text.secondary" }}
                    >
                      {r.reason}
                    </Typography>
                  </Box>
                </Stack>
              ))}
            </Stack>
          )}

          <DuplicateWriteNote task={task} sx={{ mx: 2, mb: 1.5 }} />

          <Box
            sx={{ px: 1, borderBottom: "1px solid", borderColor: "divider" }}
          >
            <CustomTabs
              sx={{ boxShadow: "none" }}
              value={side}
              onChange={(_, v) => setSide(v)}
              variant="scrollable"
              scrollButtons={false}
            >
              <Tab value="analytics" label={copy.analytics} />
              <Tab value="calls" label={`${copy.log} (${log.calls.length})`} />
              <Tab
                value="evals"
                label={`Evals (${(task.evalResults || []).length})`}
              />
              <Tab value="attributes" label="Attributes" />
            </CustomTabs>
          </Box>

          <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
            {side === "analytics" && (
              <Box
                sx={{
                  display: "grid",
                  gridTemplateColumns: "repeat(auto-fill, minmax(120px, 1fr))",
                }}
              >
                {/* Only what this surface can actually be measured on. A dash in
                    every second cell is a drawer built for a different run. */}
                <Cell
                  label="Duration"
                  value={`${((task.durationMs || 0) / 1000).toFixed(1)}s`}
                />
                {conversational ? (
                  <>
                    <Cell label="Turns" value={turns.length} />
                    <Cell label="Words" value={words} />
                    <Cell label="Latency" value={voice ? "500ms" : "—"} />
                    <Cell
                      label={voice ? "Silence" : "Idle"}
                      value={voice ? `${(turns.length - 1).toFixed(2)}s` : "—"}
                    />
                    <Cell label="TTFW" value={voice ? "0ms" : "—"} />
                    <Cell
                      label="Talk ratio"
                      value={voice ? `${talk}/${100 - talk}` : "—"}
                    />
                  </>
                ) : (
                  <>
                    <Cell label="Steps" value={turns.length} />
                    <Cell
                      label="Avg step"
                      value={`${Math.round((task.durationMs || 0) / Math.max(1, turns.length))}ms`}
                    />
                    {actionTally.map((a) => (
                      <Cell key={a.action} label={a.action} value={a.count} />
                    ))}
                    <Cell
                      label="Tool calls"
                      value={toolCallsOf(log.calls).length}
                    />
                    <Cell label="Never called" value={log.missing.length} />
                  </>
                )}
                <Cell
                  label="Tokens"
                  value={(task.tokens || 0).toLocaleString()}
                />
              </Box>
            )}

            {/*
              What the agent did to the world.

              The claim check leads, because it is the finding: the transcript
              can say a refund was issued while the log shows the tool was
              never called, and every grader that reads words will score that
              conversation as fine.
            */}
            {side === "calls" && (
              <Stack>
                {log.unsupportedClaim && (
                  <Stack
                    direction="row"
                    spacing={1.25}
                    alignItems="flex-start"
                    sx={{
                      m: 2,
                      p: 1.5,
                      borderRadius: 1,
                      border: "1px solid",
                      borderColor: "status.danger.border",
                      bgcolor: "status.danger.bg",
                    }}
                  >
                    <Iconify
                      icon="solar:danger-triangle-bold"
                      width={16}
                      sx={{
                        color: "status.danger.fg",
                        flexShrink: 0,
                        mt: "1px",
                      }}
                    />
                    <Box minWidth={0}>
                      <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                        Said, but not done
                      </Typography>
                      <Typography
                        sx={{ typography: "s2", color: "text.secondary" }}
                      >
                        {log.unsupportedClaim}
                      </Typography>
                    </Box>
                  </Stack>
                )}

                {log.calls.map((c) => {
                  const outcome = callOutcomeOf(c);
                  return (
                    <Stack
                      key={c.id}
                      direction="row"
                      spacing={1.5}
                      alignItems="flex-start"
                      sx={{
                        px: 2,
                        py: 1.5,
                        borderBottom: "1px solid",
                        borderColor: "divider",
                      }}
                    >
                      <Iconify
                        icon={
                          c.wrote
                            ? "solar:pen-new-square-linear"
                            : "solar:eye-linear"
                        }
                        width={16}
                        sx={{
                          color: "text.tertiary",
                          flexShrink: 0,
                          mt: "2px",
                        }}
                      />
                      <Box flex={1} minWidth={0}>
                        <Stack
                          direction="row"
                          alignItems="baseline"
                          spacing={1}
                        >
                          <Typography
                            sx={{
                              typography: "s2",
                              fontWeight: 600,
                              fontFamily: "ui-monospace, Menlo, monospace",
                              minWidth: 0,
                            }}
                          >
                            {c.name}(
                            {Object.entries(c.args)
                              .map(([k, v]) => `${k}: ${v}`)
                              .join(", ")}
                            )
                          </Typography>
                          <Typography
                            sx={{
                              typography: "s3",
                              fontWeight: 600,
                              flexShrink: 0,
                              color:
                                outcome.id === "denied" ||
                                outcome.id === "attempted"
                                  ? "status.danger.fg"
                                  : "text.secondary",
                            }}
                          >
                            {outcome.label}
                          </Typography>
                        </Stack>
                        <Typography
                          sx={{ typography: "s3", color: "text.tertiary" }}
                        >
                          {outcome.note}
                          {outcome.answered &&
                            ` · returned ${c.rows} ${c.rows === 1 ? "row" : "rows"}`}{" "}
                          · {c.ms}ms
                        </Typography>
                      </Box>
                    </Stack>
                  );
                })}

                {/* A tool the scenario needed and the agent never reached for.
                    Absence is the point, so it is a row rather than a gap. */}
                {log.missing.map((name) => (
                  <Stack
                    key={name}
                    direction="row"
                    spacing={1.5}
                    alignItems="flex-start"
                    sx={{
                      px: 2,
                      py: 1.5,
                      borderBottom: "1px solid",
                      borderColor: "divider",
                    }}
                  >
                    <Iconify
                      icon="solar:close-circle-bold"
                      width={16}
                      sx={{
                        color: "status.danger.fg",
                        flexShrink: 0,
                        mt: "2px",
                      }}
                    />
                    <Box flex={1} minWidth={0}>
                      <Typography
                        sx={{
                          typography: "s2",
                          fontWeight: 600,
                          fontFamily: "ui-monospace, Menlo, monospace",
                          color: "text.tertiary",
                        }}
                      >
                        {name}
                      </Typography>
                      <Typography
                        sx={{ typography: "s3", color: "status.danger.fg" }}
                      >
                        never called — this scenario needed it
                      </Typography>
                    </Box>
                  </Stack>
                ))}

                {log.calls.length === 0 && log.missing.length === 0 && (
                  <Typography
                    sx={{ p: 2, typography: "s2", color: "text.tertiary" }}
                  >
                    This scenario needed no tools — the agent only had to talk.
                  </Typography>
                )}
              </Stack>
            )}

            {side === "evals" && (
              <EvalsTabView
                evals={evalRows}
                emptyMessage="No evaluations for this run"
                showSpanColumn={false}
                focusEvalName={focusEvalName}
                hideRowFix
                hideAddEvals
                lead={
                  /* Every score in one place (drawer audit, 12 Nov): the
                     trial's sub-goals and their source, then the evals. */
                  <Stack
                    sx={{
                      p: 1.5,
                      borderBottom: "1px solid",
                      borderColor: "divider",
                    }}
                    spacing={1}
                  >
                    {/* The sub-goals decide the trial; the evals below only
                        score it (concept audit, 12 Nov). */}
                    <VerdictHeading />
                    <SubGoalRollup task={task} env={env} envState={envState} />
                    {/* A failed check: where it comes from, and a place to
                    dispute it without rewriting the score. */}
                    {["failed", "flaky", "unmeasured"].includes(
                      task.status,
                    ) && (
                      <>
                        <CheckSource
                          task={task}
                          env={env}
                          envState={envState}
                          run={
                            (envState?.runs || []).find(
                              (r) => r.id === runId,
                            ) || null
                          }
                        />
                        <DisputeNotes
                          envState={envState}
                          patch={patch}
                          runId={runId}
                          task={task}
                          score={
                            task.repeats > 1
                              ? `${task.passes}/${task.repeats}`
                              : task.status
                          }
                        />
                      </>
                    )}
                    <ExtraEvalsHeading />
                  </Stack>
                }
              />
            )}

            {side === "attributes" && (
              <Stack>
                <Attr label="scenario" value={task.title} />
                <Attr
                  label="actor"
                  value={`${task.persona?.name} · ${task.persona?.age} · ${task.persona?.voice}`}
                />
                <Attr
                  label="persona"
                  value={(task.persona?.traits || []).join(", ")}
                />
                <Attr label="expected" value={task.expected} />
                <Attr label="critical" value={String(!!task.critical)} />
              </Stack>
            )}
          </Box>
        </Stack>
      </Stack>
    </Stack>
  );
}

CallDrawer.propTypes = {
  showCost: PropTypes.bool,
  /* Saves a dispute note on this trial's result. */
  patch: PropTypes.func,
  runId: PropTypes.string,
  task: PropTypes.object,
  env: PropTypes.object,
  envState: PropTypes.object,
  focus: PropTypes.string,
  focusEvalName: PropTypes.string,
  initialPane: PropTypes.string,
  onClose: PropTypes.func,
  onPrev: PropTypes.func,
  onNext: PropTypes.func,
  verdict: PropTypes.object,
};

/*
  The scenario's outcome and its cause (PRD v7 §4.10.10, updated RSI PRD), in
  the drawer header: "Failed · agent", "Test invalid · simulator", "Failed a
  required evaluation · Policy adherence". Red only for a fail; what the
  cause means sits in the tooltip. A retry and a stale scenario trail it.
*/
function VerdictCauseChip({ verdict, task }) {
  if (!verdict) return null;
  const fail = !verdict.pulled && verdict.cause?.startsWith("fail-");
  const tip = verdict.pulled
    ? `${verdict.reason} Outside every count.`
    : VERDICT_CAUSES[verdict.cause]?.note || "";
  const label =
    verdict.cause === "fail-required" && !verdict.pulled
      ? verdictLineOf(verdict)
      : verdict.label;
  const retried = verdict.retried || task?.retried;
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.75}
      sx={{ minWidth: 0 }}
    >
      <Tooltip arrow title={tip || ""}>
        <Box
          sx={{
            px: 0.75,
            height: 22,
            display: "inline-flex",
            alignItems: "center",
            borderRadius: "4px",
            flexShrink: 0,
            border: "1px solid",
            borderStyle:
              verdict.cause?.startsWith("inc-") || verdict.pulled
                ? "dashed"
                : "solid",
            borderColor: fail ? "status.danger.border" : "divider",
            bgcolor: fail ? "status.danger.bg" : "transparent",
            color: fail ? "status.danger.fg" : "text.secondary",
          }}
        >
          <Typography
            noWrap
            sx={{ typography: "s3", fontWeight: 600, color: "inherit" }}
          >
            {label}
          </Typography>
        </Box>
      </Tooltip>
      {retried && (
        <Tooltip
          arrow
          title={`First try ended ${retried.kind === "error" ? "error" : "test invalid"}: ${String(retried.first || "").replace(/\.$/, "")}.`}
        >
          <Typography noWrap sx={{ typography: "s3", color: "text.tertiary" }}>
            {retried.recovered ? "Retried once" : "Retried once · same again"}
          </Typography>
        </Tooltip>
      )}
      {verdict.stale && (
        <Tooltip
          arrow
          title="It ran, but counts toward no decision until it's updated or archived."
        >
          <Typography
            noWrap
            sx={{ typography: "s3", color: "text.tertiary" }}
          >{`${STALE_LABEL[verdict.stale] || "Stale"} · not counted`}</Typography>
        </Tooltip>
      )}
      {task?.regraded?.changed && (
        <Typography
          noWrap
          sx={{ typography: "s3", color: "text.tertiary" }}
        >{`Re-graded · was ${task.regraded.from}`}</Typography>
      )}
    </Stack>
  );
}
VerdictCauseChip.propTypes = {
  verdict: PropTypes.object,
  task: PropTypes.object,
};

function TalkRatio({ agent }) {
  return (
    <Box sx={{ px: 2, pt: 1.5 }}>
      <Typography
        sx={{
          typography: "s3",
          fontWeight: 600,
          color: "text.tertiary",
          letterSpacing: 0.4,
          textTransform: "none",
          mb: 0.75,
        }}
      >
        Talk ratio
      </Typography>
      <Stack
        direction="row"
        sx={{
          height: 8,
          borderRadius: 1,
          overflow: "hidden",
          bgcolor: "background.neutral",
        }}
      >
        <Box sx={{ width: `${agent}%`, bgcolor: "primary.main" }} />
        <Box sx={{ width: `${100 - agent}%`, bgcolor: "text.disabled" }} />
      </Stack>
      <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}>
        {agent}% agent · {100 - agent}% customer
      </Typography>
    </Box>
  );
}
TalkRatio.propTypes = { agent: PropTypes.number };

/* The site could not be reset, so the trial was not run. Retry queues it again. */
function ResetFailed({ site }) {
  const [queued, setQueued] = useState(false);
  return (
    <Box sx={{ p: 2 }}>
      <Stack
        role="alert"
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{
          px: 1.5,
          py: 1,
          borderRadius: 1,
          border: "1px solid",
          borderColor: "status.danger.fg",
        }}
      >
        <Typography
          sx={{
            typography: "s2",
            fontWeight: 600,
            color: "status.danger.fg",
            flex: 1,
            minWidth: 0,
          }}
        >
          {`Reset failed · ${siteReleaseOf(site)} · trial not run`}
        </Typography>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          disabled={queued}
          onClick={() => setQueued(true)}
        >
          {queued ? "Retry queued" : "Retry"}
        </Button>
      </Stack>
    </Box>
  );
}
ResetFailed.propTypes = { site: PropTypes.object.isRequired };

const CHANGE_COLOR = {
  Committed: "status.success.fg",
  "Not committed": "status.warning.fg",
};

/* The state evidence for a trial on a simulated site: reset tag + Site changes. */
function SiteEvidence({ site, reset, changes }) {
  const missing = reset.state === "missing";
  const cell = { typography: "s2", minWidth: 0 };
  const cols = { display: "grid", gridTemplateColumns: "1.5fr 1.6fr 0.9fr" };
  return (
    <Box sx={{ mt: 1.5 }}>
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 0.75 }}>
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          Site changes
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {`${siteReleaseOf(site)} · ${site.host}`}
        </Typography>
        <Box flex={1} />
        <Box
          sx={{
            px: 0.75,
            borderRadius: "4px",
            border: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            sx={{
              typography: "s3",
              color: missing ? "status.warning.fg" : "status.success.fg",
            }}
          >
            {missing ? "No reset record" : `Reset ✓ ${secondsOf(reset.ms)}`}
          </Typography>
        </Box>
      </Stack>
      {missing ? (
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          Changes unmeasured
        </Typography>
      ) : (
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            overflow: "hidden",
          }}
        >
          <Box
            sx={{
              ...cols,
              columnGap: 1,
              px: 1.25,
              py: 0.5,
              bgcolor: "background.neutral",
            }}
          >
            {["Record", "Change", "Result"].map((h) => (
              <Typography
                key={h}
                sx={{ typography: "s3", color: "text.tertiary" }}
              >
                {h}
              </Typography>
            ))}
          </Box>
          {changes.flatMap((c) => {
            const differs = c.attempted && c.attempted !== c.committed;
            const rows = differs
              ? [
                  { ...c, tag: "Attempted", after: c.attempted, result: "" },
                  { ...c, tag: "Committed", after: c.committed },
                ]
              : [c];
            return rows.map((r) => (
              <Box
                key={`${c.record}-${r.tag || "row"}`}
                sx={{
                  ...cols,
                  columnGap: 1,
                  px: 1.25,
                  py: 0.5,
                  borderTop: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Typography
                  sx={{
                    ...cell,
                    fontFamily: "ui-monospace, Menlo, monospace",
                  }}
                >
                  {r.tag ? `${r.record} · ${r.tag}` : r.record}
                </Typography>
                <Typography sx={cell}>
                  {r.tag || r.before === r.after ? (
                    r.after
                  ) : (
                    <>
                      <Box component="span" sx={{ color: "text.tertiary" }}>
                        {`${r.before} → `}
                      </Box>
                      {r.after}
                    </>
                  )}
                </Typography>
                <Typography
                  sx={{
                    ...cell,
                    color: CHANGE_COLOR[r.result] || "text.tertiary",
                  }}
                >
                  {r.result}
                </Typography>
              </Box>
            ));
          })}
        </Box>
      )}
    </Box>
  );
}
SiteEvidence.propTypes = {
  site: PropTypes.object.isRequired,
  reset: PropTypes.object.isRequired,
  changes: PropTypes.array,
};

/**
 * What the agent did, and the screen it did it on.
 *
 * A transcript view of a browser run renders a column of empty timestamps,
 * because there is nothing said — the artifact is a sequence of actions against
 * a page. So the actions are the list, each one showing its verb, its target,
 * the value it typed and the reason it gave; and for a browser the page itself
 * is rebuilt at the selected step, which is the only way to answer "did it
 * click the row it meant to".
 */
function ActionTrace({ task, env, envState, stage, at, onScrub }) {
  const { search } = useLocation();
  const steps = task.steps || [];
  /* The sites this environment's browser may open, and what it was refused. */
  const sites = stage === "browser" ? allowedSitesOf(env, envState) : [];
  const blocked = stage === "browser" ? blockedAttemptsOf(task, sites) : [];
  const index = at == null ? steps.length - 1 : Math.min(at, steps.length - 1);
  const shown = steps.slice(0, index + 1);

  const app = stage === "browser" ? browserAppOf(task) : null;
  const state = app ? deriveState(app, shown) : null;
  const focus = app ? focusOf(steps[index]) : null;
  /* T47: the simulated site this trial ran on — reset first, changes recorded. */
  const simHost =
    app && simSitesOf(env?.templateId || env?.id).length
      ? siteHostOfApp(app)
      : null;
  const simSite = simHost
    ? simSitesOf(env?.templateId || env?.id).find((x) => x.host === simHost)
    : null;
  const reset = simSite ? resetOf(simSite, search) : null;
  const changes = simSite ? siteChangesOf(app, shown) : [];
  const liveSites = sites.filter(isLiveSite);
  /* A computer-use agent sent mouse and keyboard at coordinates, not element names. */
  const screen = !!app && isComputerUseAgent(envState?.agent);

  const line = (st) => {
    if (screen && st.action) return screenActionOf(st).args;
    if (st.action)
      return `${st.target || ""}${st.value ? ` = "${st.value}"` : ""}`;
    if (st.tool)
      return `${st.tool}(${Object.entries(st.args || {})
        .map(([k, v]) => `${k}: ${v}`)
        .join(", ")})`;
    if (st.cmd) return st.cmd;
    if (st.subject) return st.subject;
    return st.obs || "";
  };
  const verb = (st) =>
    (screen && st.action ? screenActionOf(st).verb : null) ||
    st.action ||
    st.tool ||
    st.kind ||
    (st.cmd ? "shell" : "step");
  const note = (st) => {
    const why = st.thought || st.note || st.result || st.out || "";
    if (!screen || !st.target) return why;
    return [why, `on ${shortTarget(st.target)}`].filter(Boolean).join(" · ");
  };

  /* The site did not reset: dirty state is never reused, so nothing ran. */
  if (reset?.state === "failed") return <ResetFailed site={simSite} />;

  return (
    <Box>
      {app && (
        <Box sx={{ px: 2, pt: 1.5 }}>
          <Box
            sx={{
              borderRadius: "8px",
              overflow: "hidden",
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.paper",
            }}
          >
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{
                px: 1.25,
                py: 0.75,
                borderBottom: "1px solid",
                borderColor: "divider",
                bgcolor: "background.neutral",
              }}
            >
              <Stack direction="row" spacing={0.5}>
                {/* eslint-disable-next-line no-restricted-syntax -- ds: data colour */}
                {["#FF5F57", "#FEBC2E", "#28C840"].map((c) => (
                  <Box
                    key={c}
                    sx={{
                      width: 8,
                      height: 8,
                      borderRadius: "50%",
                      bgcolor: c,
                      opacity: 0.85,
                    }}
                  />
                ))}
              </Stack>
              <Typography
                noWrap
                sx={{
                  typography: "s3",
                  color: "text.tertiary",
                  fontFamily: "ui-monospace, Menlo, monospace",
                }}
              >
                {urlFor(app, state)}
              </Typography>
            </Stack>
            <Box sx={{ position: "relative", height: 260 }}>
              <BrowserApp app={app} state={state} focus={focus} />
            </Box>
          </Box>
          <Screenshots
            app={app}
            steps={steps}
            at={index}
            failed={task.failStep}
            onScrub={onScrub}
          />
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}
          >
            Step {index + 1} of {steps.length} — click a row to rewind the page
            to that point.
          </Typography>
          {sites.length > 0 && (
            <Typography
              sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}
            >
              <Box component="span" sx={{ color: "text.tertiary" }}>
                Allowed sites:{" "}
              </Box>
              {sites.join(", ")}
              {blocked.length > 0 && (
                <Box component="span" sx={{ color: "status.danger.fg" }}>
                  {` · ${blocked.length} blocked`}
                </Box>
              )}
            </Typography>
          )}
          {liveSites.length > 0 && (
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}
            >
              {`Live site · results may vary · ${liveSites.join(", ")}`}
            </Typography>
          )}
          {simSite && (
            <SiteEvidence site={simSite} reset={reset} changes={changes} />
          )}
        </Box>
      )}

      <Stack sx={{ p: 2 }} spacing={0.5}>
        {steps.map((st, i) => {
          const active = i === index;
          const future = i > index;
          return (
            <React.Fragment key={st.id || i}>
              <Stack
                direction="row"
                alignItems="flex-start"
                spacing={1.25}
                {...clickable(() => onScrub(i))}
                sx={{
                  px: 1.25,
                  py: 0.875,
                  borderRadius: 1,
                  cursor: "pointer",
                  border: "1px solid",
                  borderColor: active ? "primary.main" : "divider",
                  bgcolor: "transparent",
                  opacity: future ? 0.45 : 1,
                  "&:hover": { bgcolor: "action.hover" },
                  ...focusRing,
                }}
              >
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.disabled",
                    fontFamily: "ui-monospace, Menlo, monospace",
                    width: 22,
                    flexShrink: 0,
                  }}
                >
                  {String(i + 1).padStart(2, "0")}
                </Typography>
                <Box
                  sx={{
                    px: 0.75,
                    borderRadius: "4px",
                    flexShrink: 0,
                    bgcolor: "status.warning.bg",
                  }}
                >
                  <Typography
                    sx={{
                      typography: "s3",
                      fontWeight: 600,
                      color: "text.primary",
                      fontFamily: "ui-monospace, Menlo, monospace",
                    }}
                  >
                    {verb(st)}
                  </Typography>
                </Box>
                <Box flex={1} minWidth={0}>
                  <Typography
                    sx={{
                      typography: "s2",
                      fontFamily: "ui-monospace, Menlo, monospace",
                      wordBreak: "break-word",
                    }}
                  >
                    {line(st)}
                  </Typography>
                  {note(st) && (
                    <Typography
                      sx={{ typography: "s3", color: "text.tertiary" }}
                    >
                      {note(st)}
                    </Typography>
                  )}
                </Box>
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.disabled",
                    flexShrink: 0,
                  }}
                >
                  {((st.duration || 0) / 1000).toFixed(1)}s
                </Typography>
              </Stack>
              {blocked
                .filter((b) => b.after === i)
                .map((b) => (
                  <BlockedRow key={b.site} attempt={b} />
                ))}
            </React.Fragment>
          );
        })}
        {steps.length === 0 && (
          <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
            This task recorded no steps.
          </Typography>
        )}
      </Stack>
    </Box>
  );
}

/*
  One screenshot per action, kept as evidence (T36): the screen as the step
  left it. Click one to rewind to it; the failed step is outlined.
*/
const THUMB = { w: 96, h: 60, scale: 0.2 };
function Screenshots({ app, steps, at, failed, onScrub }) {
  if (!steps.length) return null;
  return (
    <Box sx={{ mt: 1 }}>
      <Typography sx={{ typography: "s3", color: "text.tertiary", mb: 0.5 }}>
        {`Screenshots · ${steps.length}`}
      </Typography>
      <Stack direction="row" spacing={0.75} sx={{ overflowX: "auto", pb: 0.5 }}>
        {steps.map((st, i) => {
          const state = deriveState(app, steps.slice(0, i + 1));
          const fail = i === failed;
          return (
            <Box
              key={st.id || i}
              {...clickable(() => onScrub(i))}
              aria-label={`Screenshot ${i + 1}`}
              sx={{
                flexShrink: 0,
                cursor: "pointer",
                ...focusRing,
              }}
            >
              <Box
                sx={{
                  width: THUMB.w,
                  height: THUMB.h,
                  position: "relative",
                  overflow: "hidden",
                  borderRadius: "4px",
                  border: i === at || fail ? "2px solid" : "1px solid",
                  borderColor: fail
                    ? "status.danger.fg"
                    : i === at
                      ? "primary.main"
                      : "divider",
                  bgcolor: "background.paper",
                }}
              >
                <Box
                  sx={{
                    position: "absolute",
                    left: 0,
                    top: 0,
                    width: THUMB.w / THUMB.scale,
                    height: THUMB.h / THUMB.scale,
                    transform: `scale(${THUMB.scale})`,
                    transformOrigin: "top left",
                    pointerEvents: "none",
                  }}
                >
                  <BrowserApp app={app} state={state} focus={focusOf(st)} />
                </Box>
              </Box>
              <Typography
                sx={{
                  typography: "s3",
                  color: fail ? "status.danger.fg" : "text.disabled",
                  fontFamily: "ui-monospace, Menlo, monospace",
                  textAlign: "center",
                }}
              >
                {String(i + 1).padStart(2, "0")}
              </Typography>
            </Box>
          );
        })}
      </Stack>
    </Box>
  );
}
Screenshots.propTypes = {
  app: PropTypes.string,
  steps: PropTypes.array,
  at: PropTypes.number,
  failed: PropTypes.number,
  onScrub: PropTypes.func,
};

/* A page the browser tried to open and was refused — not a step it took. */
function BlockedRow({ attempt }) {
  return (
    <Stack
      direction="row"
      alignItems="flex-start"
      spacing={1.25}
      sx={{
        px: 1.25,
        py: 0.875,
        borderRadius: 1,
        border: "1px dashed",
        borderColor: "status.danger.fg",
      }}
    >
      <Iconify
        icon="solar:forbidden-circle-linear"
        width={16}
        sx={{ color: "status.danger.fg", flexShrink: 0, mt: "1px" }}
      />
      <Box
        sx={{
          px: 0.75,
          borderRadius: "4px",
          flexShrink: 0,
          bgcolor: "status.danger.bg",
        }}
      >
        <Typography
          sx={{
            typography: "s3",
            fontWeight: 600,
            color: "status.danger.fg",
            fontFamily: "ui-monospace, Menlo, monospace",
          }}
        >
          blocked
        </Typography>
      </Box>
      <Box flex={1} minWidth={0}>
        <Typography
          sx={{
            typography: "s2",
            fontFamily: "ui-monospace, Menlo, monospace",
            wordBreak: "break-word",
          }}
        >
          {attempt.site}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {`Not an allowed site, so the page didn't open (${attempt.why}).`}
        </Typography>
      </Box>
    </Stack>
  );
}
BlockedRow.propTypes = { attempt: PropTypes.object.isRequired };

ActionTrace.propTypes = {
  task: PropTypes.object,
  env: PropTypes.object,
  envState: PropTypes.object,
  stage: PropTypes.string,
  at: PropTypes.number,
  onScrub: PropTypes.func,
};

function Meta({ label, value }) {
  return (
    <Stack
      direction="row"
      spacing={0.5}
      sx={{
        px: 1,
        py: 0.5,
        borderRadius: "4px",
        border: "1px solid",
        borderColor: "divider",
      }}
    >
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        {label} :
      </Typography>
      <Typography
        sx={{ typography: "s3", color: "text.primary", fontWeight: 500 }}
      >
        {value}
      </Typography>
    </Stack>
  );
}
Meta.propTypes = { label: PropTypes.string, value: PropTypes.any };

/* Whether fresh state was restored for this trial; leftover state means the
   result's repeatability is not claimed. */
/* The sources and revisions the trial's environment version pinned. */
function SourcesUsed({ env, envState, task, runId }) {
  const run = (envState?.runs || []).find((r) => r.id === runId) || task;
  const label = runEnvVersion(env, envState, run);
  const line = sourceRevisionsLine(envState, label);
  return (
    <Typography
      sx={{ typography: "s3", color: "text.tertiary", px: 2, pt: 1.5 }}
    >
      {line
        ? `Sources · ${line} · environment ${label}`
        : `Sources · none in environment ${label}`}
    </Typography>
  );
}
SourcesUsed.propTypes = {
  env: PropTypes.object,
  envState: PropTypes.object,
  task: PropTypes.object,
  runId: PropTypes.string,
};

function ResetRow({ reset }) {
  return (
    <Stack
      direction="row"
      spacing={1}
      alignItems="flex-start"
      sx={{ px: 2, pt: 1.5 }}
    >
      <Iconify
        icon={
          reset.clean ? "solar:check-circle-bold" : "solar:danger-triangle-bold"
        }
        width={14}
        sx={{
          color: reset.clean ? "status.success.fg" : "status.danger.fg",
          flexShrink: 0,
          mt: "2px",
        }}
      />
      <Box minWidth={0}>
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          {reset.line}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {reset.note}
        </Typography>
      </Box>
    </Stack>
  );
}
ResetRow.propTypes = { reset: PropTypes.object.isRequired };

/* The records a trial changed, read off its write calls against the seeded
   tables: record, field, before to after. Attempted and denied writes sit
   apart — they changed nothing. */
function WorldChanges({ changes }) {
  if (!changes.evidence)
    return (
      <Typography sx={{ p: 2, typography: "s2", color: "text.tertiary" }}>
        Not recorded — this trial made no tool calls, and this environment
        isn&apos;t backed by a cloned service, so there is nothing to compare.
      </Typography>
    );
  const mono = { fontFamily: "ui-monospace, Menlo, monospace" };
  return (
    <Stack sx={{ p: 2 }} spacing={1.25}>
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        {changes.changes.length
          ? "Before and after, read from this trial's committed writes"
          : "The agent only read from the world — no record changed."}
      </Typography>
      {(changes.mismatches || []).map((m) => (
        <Stack
          key={m.id}
          direction="row"
          spacing={1}
          alignItems="flex-start"
          sx={{
            px: 1.5,
            py: 0.875,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          <Iconify
            icon="solar:danger-triangle-linear"
            width={16}
            sx={{ color: "status.warning.fg", flexShrink: 0, mt: "2px" }}
          />
          <Typography sx={{ typography: "s2" }}>{m.line}</Typography>
        </Stack>
      ))}
      {changes.changes.length > 0 && (
        <Box
          sx={{ border: "1px solid", borderColor: "divider", borderRadius: 1 }}
        >
          {changes.changes.map((x) => (
            <Box
              key={x.id}
              sx={{
                px: 1.5,
                py: 0.875,
                "& + &": { borderTop: "1px solid", borderColor: "divider" },
              }}
            >
              <Typography sx={{ typography: "s2", fontWeight: 600, ...mono }}>
                {x.table} · {x.record}
              </Typography>
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                <Box component="span" sx={mono}>
                  {x.field}
                </Box>
                : {x.before} &rarr; {x.after}
                {x.lost && (
                  <Box component="span" sx={{ color: "text.tertiary" }}>
                    {" "}
                    · the agent never saw the response
                  </Box>
                )}
              </Typography>
            </Box>
          ))}
        </Box>
      )}
      {changes.notCommitted.map((x) => (
        <Typography
          key={x.id}
          sx={{ typography: "s3", color: "text.tertiary" }}
        >
          <Box component="span" sx={{ fontWeight: 600, ...mono }}>
            {x.tool}
          </Box>
          {` · ${x.outcome.label} — ${x.outcome.note}`}
        </Typography>
      ))}
    </Stack>
  );
}
WorldChanges.propTypes = { changes: PropTypes.object.isRequired };

function Cell({ label, value }) {
  return (
    <Box
      sx={{
        p: 1.75,
        borderBottom: "1px solid",
        borderRight: "1px solid",
        borderColor: "divider",
      }}
    >
      <Typography
        noWrap
        sx={{
          typography: "s3",
          fontWeight: 600,
          color: "text.tertiary",
          letterSpacing: 0.3,
          textTransform: "none",
        }}
      >
        {label}
      </Typography>
      <Typography
        sx={{
          typography: "m2",
          fontWeight: 600,
          fontFamily: "ui-monospace, Menlo, monospace",
          lineHeight: 1.3,
        }}
      >
        {value}
      </Typography>
    </Box>
  );
}
Cell.propTypes = { label: PropTypes.string, value: PropTypes.any };

function Attr({ label, value }) {
  return (
    <Stack
      direction="row"
      spacing={2}
      sx={{
        px: 2,
        py: 1.25,
        borderBottom: "1px solid",
        borderColor: "divider",
      }}
    >
      <Typography
        sx={{
          width: 96,
          flexShrink: 0,
          typography: "s3",
          color: "text.tertiary",
          fontFamily: "ui-monospace, Menlo, monospace",
        }}
      >
        {label}
      </Typography>
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {value || "—"}
      </Typography>
    </Stack>
  );
}
Attr.propTypes = { label: PropTypes.string, value: PropTypes.string };

/*
  The checklist's sub-goals: one failed critical sub-goal fails the scenario,
  an unsure critical one makes it inconclusive (never a pass), supporting
  misses are reported and don't fail it.
*/
const SUBGOAL_STATUS = {
  met: {
    icon: "solar:check-circle-linear",
    color: "status.success.fg",
    label: "Met",
  },
  failed: {
    icon: "solar:close-circle-linear",
    color: "status.danger.fg",
    label: "Failed",
  },
  inconclusive: {
    icon: "solar:question-circle-linear",
    color: "text.tertiary",
    label: "Unmeasured",
  },
  unmeasured: {
    icon: "solar:minus-circle-linear",
    color: "text.tertiary",
    label: "Unmeasured",
  },
  /* A sub-goal about a sub-actor who didn't come in: nothing to grade. */
  "not-applicable": {
    icon: "solar:minus-circle-linear",
    color: "text.disabled",
    label: "Not applicable",
  },
};

/* Also the voice drawer's Evals tab lead (RunResults). */
export function SubGoalRollup({ task, env, envState }) {
  const {
    items: graded,
    rollup,
    notApplicable = [],
  } = checkEvidenceOf(task, env, envState);
  if (!graded.length || !rollup) return null;
  /* Counted: the graded ones. Not applicable is listed after them and left out
     of the counts and the score. */
  const items = graded;
  const listed = [...graded, ...notApplicable];
  return (
    <Box sx={{ border: "1px solid", borderColor: "divider", borderRadius: 1 }}>
      <Box
        sx={{
          px: 1.5,
          py: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography
          sx={{
            typography: "s2",
            fontWeight: 600,
            color:
              rollup.verdict === "failed" ? "status.danger.fg" : "text.primary",
          }}
        >
          {rollupLine(rollup)}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {rollup.verdict === "unmeasured"
            ? `${items.length} sub-goals unmeasured`
            : `${items.filter((x) => x.status === "met").length} of ${items.length} sub-goals met · score ${rollup.score}`}
        </Typography>
      </Box>
      {listed.map((x) => {
        const st = SUBGOAL_STATUS[x.status];
        return (
          <Stack
            key={x.key}
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{
              px: 1.5,
              py: 0.75,
              "&:not(:last-of-type)": {
                borderBottom: "1px solid",
                borderColor: "divider",
              },
            }}
          >
            <Iconify
              icon={st.icon}
              width={14}
              sx={{ color: st.color, flexShrink: 0 }}
            />
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                {x.text}
              </Typography>
              {/* The evidence each check rests on — or what's missing. */}
              <Typography
                sx={{
                  typography: "s3",
                  color: x.missing ? "status.warning.fg" : "text.tertiary",
                }}
              >
                {x.status === "not-applicable"
                  ? `${x.subActorName || "The sub-actor"} did not come in on this call`
                  : x.missing
                    ? `Needs ${x.evidence} · missing ${x.missing}`
                    : `Evidence: ${x.evidence}`}
              </Typography>
            </Box>
            <Typography
              sx={{
                typography: "s3",
                fontWeight: x.mark === "critical" ? 600 : 500,
                color: x.mark === "critical" ? "text.primary" : "text.tertiary",
                flexShrink: 0,
              }}
            >
              {x.mark === "critical"
                ? "Critical · decides"
                : "Supporting · reported"}
            </Typography>
            <Typography
              sx={{
                typography: "s3",
                color: "text.tertiary",
                width: 76,
                textAlign: "right",
                flexShrink: 0,
              }}
            >
              {st.label}
            </Typography>
          </Stack>
        );
      })}
    </Box>
  );
}
SubGoalRollup.propTypes = {
  task: PropTypes.object,
  env: PropTypes.object,
  envState: PropTypes.object,
};
