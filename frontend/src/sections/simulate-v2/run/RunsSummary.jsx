import { runStatus } from "./runStatus";
import { runViaOf } from "../_mock/runVia";
import PropTypes from "prop-types";
import { requiredEvalIds } from "../_mock/evals";
import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import RunsOverview from "./RunsOverview";
import {
  firstRunOf,
  unfinishedCallsOf,
  previousRunOf,
  runStatsOf,
  alignedStatsOf,
  sameEnvVersion,
} from "../_mock/runCompare";
import { gradedRunOf } from "../_mock/gradedRun";
import {
  Box,
  Stack,
  Typography,
  Button,
  Checkbox,
  Popover,
  Tooltip,
  ButtonBase,
  IconButton,
  Menu,
  MenuItem,
  ListItemText,
  ListItemIcon,
  Table,
  TableHead,
  TableBody,
  TableRow,
  TableCell,
} from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { improvementPath } from "../improvements/improvementNav";
import {
  runSummaries,
  evalSeries,
  trialSummaries,
  RUN_COLORS,
} from "../_mock/comparison";
import { TRIAL_CAP, DEMO_QUEUED_ROW } from "../_mock/runList";
import { currentEnvVersion, currentAgentVersion } from "../_mock/versions";
import {
  improvementOf,
  isCandidateRun,
  runIdentityOf,
} from "../_mock/runIdentity";
import { currentVersionName } from "../_mock/envSnapshot";
import { staleScenarios } from "../_mock/proofs";
import WinnerDrawer from "./WinnerDrawer";
import FromImprovement from "./FromImprovement";
import AppliedEvalsDrawer from "../workspace/evals/AppliedEvalsDrawer";
import { allMetrics, deltaAgainst, statsDeltaOf } from "../_mock/winner";
import { heldFixedAcross } from "../_mock/compareHeld";
import { runPlanHref } from "../_mock/runPlanLink";
import { estimateRunPlan, rangeLabel } from "../_mock/pricing";
import { runCreditsOf } from "../_mock/usageLedger";
import { resolveEval } from "../_mock/evals";
import { useConnectedAgents, useEnvState } from "../store";
import { improvementRowsOf } from "../improvements/improvementRows";
import { neutralCheckboxSx } from "../components/primitives";
import { Change } from "./RunsTableCells";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { ROW_HEIGHT } from "src/theme/sizes";
import { statusColors } from "src/utils/runStatus";
import { compactTokens } from "./runsTableFormat";
import { textTone } from "../components/textTone";
import AlsoRunIn from "./AlsoRunIn";
import useRunGroup from "./useRunGroup";
import { clickable, focusRing } from "../components/clickable";
import { ObjectFilterPanel } from "src/components/filter";

/* Timestamp for a run row. Falls back to startedAt and never prints
   "Invalid Date" for an in-progress run that has no finishedAt yet. */
const runTimeLabel = (r) => {
  const raw = r?.finishedAt || r?.startedAt;
  const d = raw ? new Date(raw) : null;
  if (!d || Number.isNaN(d.getTime())) return "in progress";
  return d.toLocaleString(undefined, {
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
};

/**
 * Every run this environment has had, as one table.
 *
 * A finished run used to land on its own results, which answers "how did that
 * go" and quietly makes the more useful question unanswerable: an agent is
 * modified and run again, and the only thing anyone wants to know is whether
 * it moved. So a run now lands here — the run you just finished is the last
 * row, the one before it is the row above, and the trend across every eval is
 * drawn above them.
 *
 * Selecting rows and pressing Compare opens the run detail in comparison mode.
 * The comparison is only meaningful because the scenarios belong to the
 * environment: nothing was rewritten between the runs, so a row that moved
 * moved because of the agent.
 */
/* Which run a row's deltas are read against, by the name the list shows —
   the delta's tooltip says "vs Run N". */
const againstName = (a) =>
  a ? (a.kind === "trial" ? `Run ${a.trialN}` : `Run ${a.ordinal}`) : undefined;

/* A change inside the noise two runs carry — or a rate moving under 5 pts —
   is grey, whichever column it is in. */
const calm = (d, r, against) => {
  if (!d || d.flat) return d;
  const st = statsOf(r);
  const was = against && against.id !== r.id ? statsOf(against) : null;
  const within = !!(st && was && statsDeltaOf(st, was)?.within);
  const pts = /pts$/.test(String(d.text)) ? parseFloat(d.text) : null;
  return within || (pts != null && pts < 5) ? { ...d, muted: true } : d;
};

export default function RunsSummary({ env, envState, onGo, onStart }) {
  /* Each finished run's charge, priced as its Cost tab. */
  const creditsByRun = useMemo(
    () => runCreditsOf(env, envState),
    [env, envState],
  );
  const navigate = useNavigate();
  const { patch } = useEnvState(env.id);
  const [selected, setSelected] = useState(() => []);
  const [addAnchor, setAddAnchor] = useState(null);
  /* Run again can start a run group: the same agent version in other
     environments testing it, one run each. */
  const [alsoRunIn, setAlsoRunIn] = useState([]);
  const runGroup = useRunGroup(env.id);
  const [pickingWinner, setPickingWinner] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [addEvalsOpen, setAddEvalsOpen] = useState(false);
  /* Table-only filter (the chart above keeps every run). */
  const [filters, setFilters] = useState({});
  const [filterAnchor, setFilterAnchor] = useState(null);
  /* Candidate runs — an improvement's trials and its winner run — are off
     until asked for. */

  /* The winner is kept with the environment rather than derived, because it is
     a decision someone made under stated weights — not a fact about the runs
     that could be recomputed later from different ones. */
  const winner = envState.winner || null;

  /*
    The baseline is what every other row is read against. It is a choice rather
    than a default — "the oldest run" and "the latest run" are both wrong half
    the time, and a table of deltas against a run nobody picked is worse than
    no deltas at all.
  */
  const baselineId = envState.baselineRunId || null;

  /* Each finished run carries the numbers its own page shows. */
  const summaries = useMemo(
    () =>
      runSummaries(env, envState).map((r) =>
        r.finishedAt
          ? { ...r, stats: alignedStatsOf(r, { env, envState }) }
          : r,
      ),
    [env, envState],
  );

  /*
    Trials, exposed as first-class runs.

    Each trial of an improvement run was a full execution of the candidate
    prompt against the environment — a run, by any honest reading. Product
    feedback: they should be peer runs in the list, not hidden behind a
    Trials tab. So we merge manual and trial rows into one chronological
    stream and assign a single continuous ordinal across both — Run 4, 5,
    6, … regardless of which one is a manual re-run and which is a trial.
  */
  /* Cap (TRIAL_CAP): the 8 most recent improvement runs, so the merged list
     stays readable — the latest improvements are the ones people come to
     check; "Show all" lifts it. Kept oldest-first here (the merge sorts by
     time); the table shows newest first like every other run. */
  const trialsAll = useMemo(
    () =>
      trialSummaries(env, envState)
        .slice()
        .sort(
          (a, b) => new Date(a.finishedAt || 0) - new Date(b.finishedAt || 0),
        ),
    [env, envState],
  );
  const trials = useMemo(() => trialsAll.slice(-TRIAL_CAP), [trialsAll]);

  /*
    The one source of row-level truth. Chronological, then stamped with
    a fresh ordinal so numbering runs 1..N across manual + trial without
    gaps. Chip letter is the ordinal so the badge always matches "Run N".
    parentRunOrdinal is stamped onto trial rows so the "from Run N" chip
    reads the same ordinal you can find in the list.
  */
  const mergedRaw = useMemo(() => {
    /* A run still going has no finish time yet — it sorts by when it
       started, not as the oldest run there is. */
    const when = (r) =>
      new Date(r.finishedAt || r.startedAt || Date.now()).getTime();
    const combined = [...summaries, ...trials]
      .filter((r) => !r.synthetic)
      .sort((a, b) => when(a) - when(b));
    /* A run keeps the number it was stamped with when it ran — the same one
       its own page, Insights, the digest and Compare print. Trials read as
       "Trial N" with their T badge, so they never shift a run's number. */
    const stamped = combined.map((r) =>
      r.kind === "trial" ? { ...r, ordinal: null } : r,
    );
    /* For every trial, find the ordinal of the manual run that spawned
       its improvement run — used by the "from Run N" chip on
       trial rows. Trial → optimization.fromRunId → run.ordinal. */
    const ordinalById = new Map(stamped.map((r) => [r.id, r.ordinal]));
    const parentByOptId = new Map(
      (envState.optimizations || []).map((o) => [o.id, o.fromRunId]),
    );
    return stamped.map((r) => {
      if (r.kind !== "trial") return r;
      const parentRunId = parentByOptId.get(r.selfImprovementId);
      return {
        ...r,
        parentRunOrdinal: parentRunId ? ordinalById.get(parentRunId) : null,
      };
    });
  }, [summaries, trials, envState.optimizations]);

  /*
    What the list shows: the runs of the agent only. An improvement lives on
    the run it started from (that run's Improvements tab) — interleaved here
    they buried the runs someone started. Each run says how many it has.
  */
  const { agents, state: simState } = useConnectedAgents();
  const improvementRows = useMemo(() => {
    const rowsHere = improvementRowsOf({ state: simState, agents }).filter(
      (x) => x.envId === env.id,
    );
    return rowsHere.map((row) => {
      const own = trialsAll.filter((t) => t.selfImprovementId === row.recordId);
      const record = (envState.optimizations || []).find(
        (o) => o.id === row.recordId,
      );
      const last = own[own.length - 1];
      return {
        id: `improvement:${row.recordId}`,
        kind: "improvement",
        row,
        trials: own.length,
        best: own.length ? Math.max(...own.map((t) => t.passRate || 0)) : null,
        finishedAt: last?.finishedAt || null,
        startedAt: record?.startedAt || record?.createdAt || null,
      };
    });
  }, [simState, agents, env.id, trialsAll, envState.optimizations]);
  const listed = useMemo(() => {
    const when = (r) =>
      new Date(r.finishedAt || r.startedAt || Date.now()).getTime();
    return (
      [
        /* A fix's first step is today's agent, unchanged — a run of the
         agent like any other. Only its trials are the improvement's. */
        ...mergedRaw.filter(
          (r) =>
            !isCandidateRun(r, envState) ||
            improvementOf(r, envState)?.role === "baseline",
        ),
      ]
        /* Scored the way the run's own page scores it. */
        .map((r) => gradedRunOf(env, envState, r))
        .sort((a, b) => when(a) - when(b))
    );
  }, [mergedRaw, env, envState]);
  /* The improvements started from each run, newest first. */
  const improvementsByRun = useMemo(() => {
    const m = new Map();
    improvementRows.forEach((x) => {
      const id = x.row.fromRunId;
      if (id) m.set(id, [x.row, ...(m.get(id) || [])]);
    });
    return m;
  }, [improvementRows]);
  const openImprovements = (r) => {
    const list = improvementsByRun.get(r.id) || [];
    if (list.length === 1)
      navigate(improvementPath(env.id, list[0].recordId), {
        state: {
          back: {
            to: paths.dashboard.simulate.environmentStep(env.id, "runs"),
            label: "Runs",
          },
        },
      });
    else
      navigate(
        paths.dashboard.simulate.environmentStep(env.id, "improvements"),
      );
  };

  /* Newest first for display — the run someone just finished is the top row. */
  const rows = useMemo(() => [...listed].reverse(), [listed]);

  /* Demo only: one run waiting in the queue on top, so the Queued status is
     visible. It has no results yet and stays out of the chart / compare /
     winner, which all read `rows` / `allSummaries` — but it can be selected
     and deleted, like any run nobody wants any more. */
  const tableRows = useMemo(() => {
    if (!DEMO_QUEUED_ROW || envState.demoQueuedRemoved || !rows.length)
      return rows;
    const next = Math.max(...rows.map((r) => r.ordinal || 0)) + 1;
    return [
      {
        id: QUEUED_ID,
        kind: "queued-demo",
        status: "queued",
        ordinal: next,
        letter: String(next),
        color: RUN_COLORS[(next - 1) % RUN_COLORS.length],
        agentVersion: currentAgentVersion(envState)?.label || "—",
        envVersion: currentEnvVersion(env, envState)?.label,
      },
      ...rows,
    ];
  }, [rows, env, envState]);

  /* Chart, compare, baseline lookups all read from the same merged list. */
  const allSummaries = mergedRaw;
  /* Finished runs someone started — what each row's change is read against. */
  const finishedRuns = useMemo(
    () => mergedRaw.filter((r) => r.kind !== "trial" && r.finishedAt),
    [mergedRaw],
  );

  /* Eval series is now built off the merged list so trials contribute
     points, not just manual runs. Same shape evalSeries produces. */
  const series = useMemo(() => {
    const evalDefs = (envState?.evals || [])
      .map((e) => ({ id: e.id }))
      .filter((e) => e.id);
    const rawSeries = evalSeries(
      summaries,
      envState,
    ); /* keeps colour/name mapping */
    return rawSeries.map((s) => ({
      ...s,
      data: listed.map((r) =>
        r.scores?.[s.id] == null ? null : r.scores[s.id],
      ),
    }));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [listed, summaries, envState]);

  /* One winner on this list — the one someone chose. The winner of an
     improvement run is named inside that run, not crowned here. */

  /* What every row is called — "agent v3 × env v2", and the improvement
     that produced it, if one did (its trials, and "Run winner on full
     suite"). The same helper names the run on its own page. */
  const identityOf = (r) => runIdentityOf(r, envState, env);
  /* The environment version people see — rows are read against each other
     only on the same one. */
  const versionOf = (r) => identityOf(r).env;
  /* The run name reads like dev's: "agent v2 × env v3 · scenarios v1". A run
     of an agent the environment has since swapped out keeps that agent's
     name in it. */
  const envNameOf = (r) => identityOf(r).envName;
  /* Like for like: the same environment AND scenario version. */
  const likeOf = (r) => envNameOf(r) || versionOf(r);
  /* The runs the table's changes are read from: the one picked, else each
     version's first run that a later run is measured against. */
  const baselineIds = new Set(
    baselineId
      ? [baselineId]
      : finishedRuns
          .map((r) => firstRunOf(finishedRuns, r, likeOf)?.id)
          .filter(Boolean),
  );
  const agentVersionOf = (r) => {
    const v = identityOf(r).agent || "—";
    return r.agentName ? `${r.agentName} ${v}` : v;
  };

  /* ── table filter: each field lists only the values the runs carry ── */
  /* Only what a row shows: the run name's agent and environment versions,
     Status, and the Started by cell (who · from where). */
  const facetsOf = (r) => {
    return {
      agent: [agentVersionOf(r)],
      status: [runStatus(r)],
      env: [envNameOf(r) || versionOf(r) || "—"],
      via: [r.kind === "queued-demo" ? "Console" : runViaOf(r).label],
      startedBy: r.startedBy ? [r.startedBy] : [],
    };
  };
  const filterCount = Object.values(filters).reduce(
    (n, v) => n + (Array.isArray(v) ? v.length : 0),
    0,
  );
  const shownRows = filterCount
    ? tableRows.filter((r) => {
        const f = facetsOf(r);
        return Object.entries(filters).every(
          ([k, vals]) =>
            !vals?.length || vals.some((v) => (f[k] || []).includes(v)),
        );
      })
    : tableRows;
  const choicesFor = (k) => [
    ...new Set(tableRows.flatMap((r) => facetsOf(r)[k] || [])),
  ];
  const filterFields = [
    {
      value: "agent",
      label: "Agent version",
      type: "enum",
      choices: choicesFor("agent").sort(),
    },
    {
      value: "status",
      label: "Status",
      type: "enum",
      choices: choicesFor("status"),
    },
    {
      value: "env",
      label: "Environment version",
      type: "enum",
      choices: choicesFor("env"),
    },
    {
      value: "via",
      label: "Started from",
      type: "enum",
      choices: choicesFor("via"),
    },
    {
      value: "startedBy",
      label: "Started by",
      type: "enum",
      choices: choicesFor("startedBy").sort(),
    },
  ].filter((f) => f.choices.length);
  /* The shared panel returns { field: [values] } or [{ field, value }]. */
  const applyFilters = (result) => {
    if (!result) return setFilters({});
    if (!Array.isArray(result)) return setFilters(result);
    const flat = {};
    result.forEach((x) => {
      const vals = Array.isArray(x.value)
        ? x.value
        : x.value != null
          ? [x.value]
          : [];
      if (vals.length) flat[x.field] = [...(flat[x.field] || []), ...vals];
    });
    return setFilters(flat);
  };

  /*
    The improvement's projection, held against what happened.

    Recorded when the change lands, with the number the screen showed. Only a
    run that took the same test answers it — same agent version, same env
    version, same scenario set — or the comparison says nothing.
  */
  const expectation = envState.omegaExpectation;
  const verified = useMemo(() => {
    if (!expectation) return null;
    const all = envState.scenarios.map((sc) => sc.id);
    const setOf = (ids) => [...new Set(ids)].sort().join(",");
    const wanted = setOf(
      Array.isArray(expectation.scenarios) ? expectation.scenarios : all,
    );
    return (
      summaries.find(
        (r) =>
          r.agentVersion === expectation.version &&
          r.finishedAt &&
          (!expectation.envVersion ||
            r.envVersion === expectation.envVersion) &&
          setOf(r.scenarioIds?.length ? r.scenarioIds : all) === wanted,
      ) || null
    );
  }, [expectation, summaries, envState.scenarios]);
  /* Required ones are marked — only they weigh like a pass/fail signal. */
  const evals = useMemo(() => {
    const required = new Set(requiredEvalIds(envState?.evals || []));
    return series.map((s) => ({
      id: s.id,
      name: s.name,
      color: s.color,
      required: required.has(s.id),
    }));
  }, [series, envState?.evals]);

  /* The same metric definitions the winner weights use, so a column that reads
     as an improvement here cannot count as a regression there. */
  const metrics = useMemo(
    () => Object.fromEntries(allMetrics(evals).map((m) => [m.id, m])),
    [evals],
  );

  /* Runs whose setup differs from the run before them (same environment
     version) — shown on the row and as a hollow, unjoined point on the
     chart. The agent and the trial count are the change being tested, so
     they never count; soft pins (suite, limits) still read as the same test. */
  const setupDiffs = useMemo(() => {
    const main = finishedRuns.filter((r) => r.kind !== "trial");
    const out = {};
    main.forEach((r) => {
      const prev = previousRunOf(main, r, versionOf);
      if (!prev) return;
      const differs = (
        heldFixedAcross([prev, r], env, envState)?.differs || []
      ).filter((d) => d.hard && d.id !== "agent" && d.id !== "trials");
      if (!differs.length) return;
      out[r.id] = {
        from: againstName(prev),
        labels: differs.map((d) => d.label),
        faults: differs.some((d) => d.id === "toolEnv" || d.id === "fidelity"),
      };
    });
    return out;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [finishedRuns, env, envState]);

  /* Every run on one agent version: nothing to choose between. */
  const agentKinds = new Set(
    listed.map((r) => `${r.agentVersion}|${r.agentKey || ""}`),
  );
  const singleAgent = listed.length > 0 && agentKinds.size <= 1;
  const currentAgent = currentAgentVersion(envState);
  const currentNotRun =
    !!currentAgent?.label &&
    listed.length > 0 &&
    !listed.some(
      (r) => r.kind !== "trial" && r.agentVersion === currentAgent.label,
    );

  const toggle = (id) =>
    setSelected((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id],
    );

  /*
    The baseline is what everything else is read as a change from, so it has to
    be the earlier run unless someone said otherwise. Passing the ticks in table
    order made the newest run the baseline and inverted the whole screen — a
    regression in the new version came back labelled "fixed".
  */
  const compare = () => {
    /* allSummaries includes trials, so a trial ticked in the runs list still
       reaches the compare page. Chronology is preserved by finishedAt so a
       trial slots in beside the runs it can be read against. */
    const chronological = [...allSummaries]
      .filter((r) => selected.includes(r.id))
      .sort((a, b) => new Date(a.finishedAt) - new Date(b.finishedAt))
      .map((r) => r.id);
    const ordered =
      baselineId && chronological.includes(baselineId)
        ? [baselineId, ...chronological.filter((id) => id !== baselineId)]
        : chronological;
    navigate(
      `${paths.dashboard.simulate.simulationCompare(env.id)}?runs=${ordered.join(",")}`,
    );
  };

  const setBaseline = () => {
    /* Selecting the baseline itself clears it — otherwise the only way out of
       a baseline is to pick a different one, and "compare everything against
       nothing" stops being reachable. */
    patch({ baselineRunId: selected[0] === baselineId ? null : selected[0] });
    setSelected([]);
  };

  const isTrialId = (id) => /^OPT-\d+-t\d+$/.test(id || "");
  const selectedHasTrials = selected.some(isTrialId);
  const selectedManualOnly = selected.filter((id) => !isTrialId(id));
  /* A queued run has no results, so it can be deleted but can't be a
     baseline or one side of a comparison — those count finished runs only. */
  const selectedQueued = selected.includes(QUEUED_ID);
  const selectedFinished = selected.filter((id) => id !== QUEUED_ID);

  /* Deleting runs takes the winner and the baseline with them when they
     point at something that no longer exists. Trials live under their
     improvement run — removing them means removing the run — so we
     only allow manual runs through this path and surface a note about
     any trials in the selection. */
  const removeSelected = () => {
    const gone = new Set(selectedManualOnly);
    patch({
      runs: envState.runs.filter((r) => !gone.has(r.id)),
      ...(gone.has(baselineId) ? { baselineRunId: null } : {}),
      ...(winner && gone.has(winner.runId) ? { winner: null } : {}),
      /* Taking the queued run off the queue — it never started, so there is
         nothing else to clear. */
      ...(gone.has(QUEUED_ID) ? { demoQueuedRemoved: true } : {}),
    });
    setSelected([]);
    setDeleting(false);
  };

  const baseline = allSummaries.find((r) => r.id === baselineId) || null;

  return (
    <Box
      sx={{ p: 2, display: "flex", flexDirection: "column", minHeight: "100%" }}
    >
      {currentNotRun && (
        <Stack direction="row" alignItems="center" spacing={0.5} sx={{ mb: 1 }}>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {`${currentAgent.label} hasn't run yet`}
          </Typography>
          <Button
            size="small"
            variant="text"
            onClick={() => navigate(runPlanHref(env.id))}
          >
            Run simulation
          </Button>
        </Stack>
      )}

      {/* ── did the fix do what it was projected to do ── */}
      {expectation && verified && (
        <Stack
          direction="row"
          alignItems="flex-start"
          spacing={1.5}
          sx={{
            mb: 2,
            px: 2.5,
            py: 1.75,
            borderRadius: "8px",
            border: "1px solid",
            borderColor:
              verified.passRate >= expectation.projected
                ? "status.success.border"
                : "status.warning.border",
            bgcolor:
              verified.passRate >= expectation.projected
                ? "status.success.bg"
                : "status.warning.bg",
          }}
        >
          <Iconify
            icon={
              verified.passRate >= expectation.projected
                ? "solar:check-circle-bold"
                : "solar:info-circle-bold"
            }
            width={16}
            sx={{
              color:
                verified.passRate >= expectation.projected
                  ? "status.success.fg"
                  : "status.warning.fg",
              flexShrink: 0,
              mt: "1px",
            }}
          />
          <Box flex={1} minWidth={0}>
            <Typography sx={{ typography: "s2", fontWeight: 600 }}>
              Projected {expectation.projected}%
              {expectation.projectedOn
                ? ` (${expectation.projectedOn === "held out" ? "held-back scenarios" : expectation.projectedOn})`
                : ""}{" "}
              for agent {expectation.version} — it came in at{" "}
              {verified.passRate}%
            </Typography>
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {verified.passRate >= expectation.projected
                ? `The change addressed ${expectation.addresses.length} ${expectation.addresses.length === 1 ? "scenario" : "scenarios"} and the run met the projection.`
                : `The change addressed ${expectation.addresses.length} ${expectation.addresses.length === 1 ? "scenario" : "scenarios"} and the run fell ${expectation.projected - verified.passRate} points short.`}
            </Typography>
          </Box>
          <Button
            size="small"
            onClick={() => patch({ omegaExpectation: null })}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          >
            Dismiss
          </Button>
        </Stack>
      )}

      {/* One card: the pass-rate chart, then the runs bar and the table. */}
      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
          bgcolor: "background.paper",
          overflow: "hidden",
          flex: 1,
          minHeight: 0,
          display: "flex",
          flexDirection: "column",
        }}
      >
        <RunsOverview
          embedded
          runs={listed}
          versionOf={versionOf}
          evals={evals}
          barPct={Math.round((envState.reportBar?.pass1 ?? 0.8) * 100)}
          setupDiffs={setupDiffs}
          onOpenRun={(r) =>
            navigate(paths.dashboard.simulate.simulationRun(env.id, r.id))
          }
        />

        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1,
            borderTop: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography sx={{ typography: "s1", fontWeight: 500 }}>
            Runs (
            {filterCount
              ? `${shownRows.length} of ${tableRows.length}`
              : tableRows.filter((r) => r.kind !== "improvement").length}
            )
          </Typography>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            across {envState.scenarios.length}{" "}
            {envState.scenarios.length === 1 ? "scenario" : "scenarios"}
            {" · "}
            {baseline
              ? `changes vs ${againstName(baseline)} (baseline)`
              : "changes vs the first run on each version"}
          </Typography>
          <Box flex={1} minWidth={0} />
          {/* The page's own actions while nothing is selected; a selection
              swaps in its own. */}
          {selected.length === 0 && (
            <>
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  flexShrink: 0,
                }}
              >
                Select 2 or more finished runs to compare
              </Typography>
              <Button
                variant="outlined"
                size="small"
                disabled
                sx={{ flexShrink: 0 }}
              >
                Compare
              </Button>
              <Box
                sx={{
                  width: "1px",
                  height: 20,
                  bgcolor: "divider",
                  mx: "4px !important",
                  flexShrink: 0,
                }}
              />
              <Button
                size="small"
                variant="outlined"
                onClick={(e) => setFilterAnchor(e.currentTarget)}
                startIcon={<Iconify icon="solar:filter-linear" width={15} />}
                sx={{
                  flexShrink: 0,
                  ...(filterCount && {
                    color: "primary.main",
                    borderColor: "primary.main",
                  }),
                }}
              >
                Filter{filterCount ? ` (${filterCount})` : ""}
              </Button>
              <ObjectFilterPanel
                anchorEl={filterAnchor}
                open={!!filterAnchor}
                onClose={() => setFilterAnchor(null)}
                filterFields={filterFields}
                currentFilters={filters}
                onApply={applyFilters}
                aiPlaceholder="Ask AI — e.g. 'v2 runs started from CI'"
                placement="bottom-end"
              />
              {/* Only where the page has no Run simulation button of its own
                  (Improvements). */}
              {onStart && (
                <Button
                  variant="outlined"
                  size="small"
                  onClick={(e) => setAddAnchor(e.currentTarget)}
                  startIcon={
                    <Iconify icon="solar:test-tube-linear" width={15} />
                  }
                  sx={{ flexShrink: 0 }}
                >
                  Add more runs
                </Button>
              )}
              <Button
                variant="outlined"
                size="small"
                onClick={() => setAddEvalsOpen(true)}
                startIcon={
                  <Iconify icon="solar:add-circle-linear" width={15} />
                }
                sx={{ flexShrink: 0 }}
              >
                Add evals
              </Button>
              {/* The label does not change once a winner exists. */}
              <Tooltip
                arrow
                title={
                  singleAgent
                    ? `All runs use agent ${listed[0].agentVersion} — nothing to choose`
                    : ""
                }
              >
                <Box component="span" sx={{ display: "inline-flex" }}>
                  <Button
                    variant="outlined"
                    size="small"
                    disabled={singleAgent}
                    onClick={() => setPickingWinner(true)}
                    startIcon={
                      <Iconify icon="solar:cup-star-linear" width={15} />
                    }
                  >
                    Choose winner
                  </Button>
                </Box>
              </Tooltip>
            </>
          )}
          {selected.length === 0 && baseline && (
            <Button
              variant="outlined"
              size="small"
              onClick={() => patch({ baselineRunId: null })}
              startIcon={<Iconify icon="solar:close-linear" width={14} />}
              sx={{ color: "primary.main", flexShrink: 0 }}
            >
              Remove baseline
            </Button>
          )}
          {selected.length > 0 && (
            <>
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  flexShrink: 0,
                }}
              >
                {selected.length} selected
              </Typography>
              <Button
                size="small"
                onClick={() => setSelected([])}
                sx={{ flexShrink: 0 }}
              >
                Clear
              </Button>
              {/* One run is a baseline; two or more is a comparison. A queued
                  run is neither — with one in the selection, only Delete
                  applies to it. */}
              {selected.length === 1 && !selectedQueued ? (
                <Button
                  variant="outlined"
                  size="small"
                  onClick={setBaseline}
                  startIcon={
                    <Iconify icon="solar:transfer-vertical-linear" width={15} />
                  }
                  sx={{ flexShrink: 0 }}
                >
                  {selected[0] === baselineId
                    ? "Clear baseline"
                    : "Set as baseline"}
                </Button>
              ) : (
                selectedFinished.length >= 2 &&
                !selectedQueued && (
                  <Button
                    variant="outlined"
                    size="small"
                    onClick={compare}
                    startIcon={
                      <Iconify
                        icon="solar:transfer-horizontal-linear"
                        width={15}
                      />
                    }
                    sx={{ flexShrink: 0 }}
                  >
                    Compare
                  </Button>
                )
              )}
              <Button
                variant="outlined"
                size="small"
                onClick={() => setDeleting(true)}
                startIcon={
                  <Iconify icon="solar:trash-bin-trash-linear" width={15} />
                }
                sx={{ flexShrink: 0 }}
              >
                Delete
              </Button>
            </>
          )}
        </Stack>

        {filterCount > 0 && shownRows.length === 0 && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{
              px: 2.5,
              py: 2,
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              No runs match these filters.
            </Typography>
            <Button size="small" variant="text" onClick={() => setFilters({})}>
              Clear filters
            </Button>
          </Stack>
        )}

        {/* Scrolls both ways inside the card under a pinned header. */}
        <Box sx={{ overflow: "auto", flex: 1, minHeight: 0 }}>
          <Table stickyHeader size="small" sx={{ minWidth: 720 }}>
            <TableHead>
              <TableRow
                sx={{
                  "& th": {
                    border: 0,
                    py: 1,
                    typography: "s3",
                    color: "text.subtitle",
                    whiteSpace: "nowrap",
                  },
                }}
              >
                <TableCell padding="checkbox" />
                <TableCell>Run</TableCell>
                <TableCell>Status</TableCell>
                <TableCell align="right">Scenarios</TableCell>
                <TableCell align="right" title="Repeats per scenario">
                  Trials
                </TableCell>
                <TableCell align="right" title="Scenarios × repeats">
                  Simulations
                </TableCell>
                <TableCell
                  align="right"
                  title="Scenarios that passed a majority of repeats"
                >
                  Scenario pass
                </TableCell>
                <TableCell align="right" title="Every repeat counted">
                  Call pass
                </TableCell>
                <TableCell
                  align="right"
                  title="Passed some repeats and failed others"
                >
                  Flaky
                </TableCell>
                <TableCell align="right" title="Start to finish">
                  Duration
                </TableCell>
                <TableCell align="right">Tokens</TableCell>
                <TableCell align="right">Cost</TableCell>
                {evals.map((e) => (
                  <TableCell key={e.id} align="right" title={e.name}>
                    {e.name}
                  </TableCell>
                ))}
                <TableCell title="Who started it">Started by</TableCell>
                <TableCell
                  padding="none"
                  sx={{ position: "sticky", right: 0, width: 0 }}
                />
              </TableRow>
            </TableHead>
            <TableBody>
              {shownRows.map((r) => {
                const picked = selected.includes(r.id);
                const won = winner?.runId === r.id;
                const queued = r.kind === "queued-demo";
                const trial = r.kind === "trial";
                /* What this row's red and green numbers are read against: the
                   baseline someone picked, else the first finished run on the
                   same environment and scenario version. A run with no
                   results, or on another version, shows no deltas. */
                const against = !r.finishedAt
                  ? null
                  : baseline
                    ? sameEnvVersion(baseline, r, likeOf)
                      ? baseline
                      : null
                    : trial
                      ? null
                      : firstRunOf(finishedRuns, r, likeOf);
                const vs = againstName(against);
                const st = statsOf(r);
                const scenarios = (
                  r.tasks?.length ? r.tasks : r.trialTasks || []
                ).length;
                const open = () =>
                  navigate(
                    paths.dashboard.simulate.simulationRun(env.id, r.id),
                  );
                /* Like dev: the agent, then the environment it ran against. */
                const pairing = [
                  agentVersionOf(r) !== "—" && `agent ${agentVersionOf(r)}`,
                  envNameOf(r),
                ]
                  .filter(Boolean)
                  .join(" × ");
                const name = `Run ${trial ? r.trialN : r.ordinal}${pairing ? ` · ${pairing}` : ""}`;
                const delta = (metric) =>
                  calm(deltaAgainst(metric, r, against), r, against);
                return (
                  <TableRow
                    key={r.id}
                    hover={!queued}
                    selected={picked}
                    sx={{
                      cursor: queued ? "default" : "pointer",
                      "& td": {
                        border: 0,
                        borderTop: "1px solid",
                        borderColor: "divider",
                        py: 0.5,
                        height: ROW_HEIGHT.twoLine,
                        whiteSpace: "nowrap",
                      },
                      "&:hover .row-menu": { opacity: 1 },
                      ...focusRing,
                    }}
                    {...(queued ? {} : clickable(open, { role: "link" }))}
                  >
                    <TableCell
                      padding="checkbox"
                      onClick={(e) => e.stopPropagation()}
                    >
                      <Checkbox
                        size="small"
                        checked={picked}
                        onChange={() => toggle(r.id)}
                        inputProps={{
                          "aria-label": `Select Run ${trial ? r.trialN : r.ordinal}`,
                        }}
                        sx={{ p: 0.5, ...neutralCheckboxSx }}
                      />
                    </TableCell>
                    <TableCell>
                      <Stack
                        direction="row"
                        alignItems="center"
                        spacing={1.25}
                        sx={{ minWidth: 0 }}
                      >
                        <Box
                          sx={{
                            width: 22,
                            height: 22,
                            borderRadius: "4px",
                            flexShrink: 0,
                            display: "grid",
                            placeItems: "center",
                            bgcolor: "action.selected",
                            color: textTone(r.color),
                            typography: "s3",
                            fontWeight: 500,
                            fontVariantNumeric: "tabular-nums",
                          }}
                        >
                          {r.letter}
                        </Box>
                        <Box minWidth={0}>
                          <Stack
                            direction="row"
                            alignItems="center"
                            spacing={0.75}
                            sx={{ minWidth: 0 }}
                          >
                            <Typography
                              noWrap
                              sx={{
                                typography: "s2",
                                fontWeight: "fontWeightSemiBold",
                              }}
                            >
                              {name}
                              {setupDiffs[r.id] && (
                                <Tooltip
                                  arrow
                                  title={`Setup differs from ${setupDiffs[r.id].from}: ${setupDiffs[r.id].labels.join(", ")}`}
                                >
                                  <Box
                                    component="span"
                                    sx={{ color: "status.warning.fg" }}
                                  >
                                    {setupDiffs[r.id].faults
                                      ? " · tool faults"
                                      : " · different setup"}
                                  </Box>
                                </Tooltip>
                              )}
                            </Typography>
                            {/* Started with runs in other environments — the
                                same agent version, one run each. */}
                            {r.group?.members?.length > 1 && (
                              <Tooltip
                                arrow
                                title={`Run group · agent ${r.group.agentVersion || r.agentVersion} also ran in ${r.group.members
                                  .filter((m) => m.envId !== env.id)
                                  .map((m) => m.envName)
                                  .join(
                                    ", ",
                                  )}. Open the run to read them side by side.`}
                              >
                                <Typography
                                  noWrap
                                  sx={{
                                    typography: "s3",
                                    color: "text.subtitle",
                                    flexShrink: 0,
                                  }}
                                >
                                  · group of {r.group.members.length}
                                </Typography>
                              </Tooltip>
                            )}
                            {r.toolGap?.length > 0 && (
                              <Tooltip
                                arrow
                                title={`Run anyway on ${identityOf(r).envName || `environment ${r.envVersion}`}, which can't answer ${r.toolGap.join(", ")}. Scenarios that call ${r.toolGap.length === 1 ? "it" : "them"} are not measured.`}
                              >
                                <Box
                                  sx={{
                                    display: "inline-flex",
                                    flexShrink: 0,
                                    color: "text.secondary",
                                  }}
                                >
                                  <Iconify
                                    icon="solar:plug-circle-linear"
                                    width={16}
                                  />
                                </Box>
                              </Tooltip>
                            )}
                            {baselineIds.has(r.id) && (
                              <Typography
                                sx={{
                                  px: 0.75,
                                  py: 0.125,
                                  borderRadius: "4px",
                                  flexShrink: 0,
                                  typography: "s3",
                                  fontWeight: 600,
                                  color: "primary.main",
                                  bgcolor: "status.discovery.bg",
                                }}
                              >
                                Baseline
                              </Typography>
                            )}
                            {won && (
                              <Stack
                                direction="row"
                                alignItems="center"
                                spacing={0.375}
                                sx={{
                                  px: 0.75,
                                  py: 0.125,
                                  borderRadius: "4px",
                                  flexShrink: 0,
                                  bgcolor: "status.warning.bg",
                                }}
                              >
                                <Iconify
                                  icon="solar:cup-star-bold"
                                  width={12}
                                  sx={{ color: "status.warning.fg" }}
                                />
                                <Typography
                                  sx={{
                                    typography: "s3",
                                    fontWeight: 600,
                                    color: "text.primary",
                                  }}
                                >
                                  Winner
                                </Typography>
                              </Stack>
                            )}
                            {/* Twin-backed runs that stamped the count when
                                they were recorded. */}
                            {typeof r.twinWrites === "number" && (
                              <Stack
                                direction="row"
                                alignItems="center"
                                spacing={0.375}
                                sx={{
                                  px: 0.75,
                                  py: 0.125,
                                  borderRadius: "4px",
                                  flexShrink: 0,
                                  bgcolor: "status.discovery.bg",
                                }}
                              >
                                <Iconify
                                  icon="solar:pen-2-linear"
                                  width={12}
                                  sx={{ color: "primary.main" }}
                                />
                                <Typography
                                  sx={{
                                    typography: "s3",
                                    fontWeight: 600,
                                    color: "primary.main",
                                  }}
                                >
                                  {r.twinWrites} write
                                  {r.twinWrites === 1 ? "" : "s"}
                                </Typography>
                              </Stack>
                            )}
                          </Stack>
                          <RunDetail
                            improvement={identityOf(r).improvement}
                            text={queued ? "waiting to start" : runTimeLabel(r)}
                          />
                        </Box>
                      </Stack>
                    </TableCell>
                    <TableCell>
                      <StatusCell
                        status={queued ? "Queued" : runStatus(r)}
                        unfinished={queued ? null : unfinishedCallsOf(r)}
                        improvements={improvementsByRun.get(r.id)}
                        onOpenImprovements={() => openImprovements(r)}
                      />
                    </TableCell>
                    <NumCell value={scenarios || DASH} />
                    <NumCell value={queued ? DASH : r.repeats ?? 1} />
                    <NumCell value={st ? st.calls.toLocaleString() : DASH} />
                    <ScenarioPassCell r={r} st={st} against={against} />
                    <CallPassCell r={r} st={st} against={against} />
                    <NumCell
                      value={
                        st ? (
                          <>
                            {st.flaky}
                            <Change
                              delta={calm(
                                countDelta(
                                  st.flaky,
                                  against ? statsOf(against)?.flaky : null,
                                ),
                                r,
                                against,
                              )}
                              against={vs}
                            />
                          </>
                        ) : (
                          DASH
                        )
                      }
                      muted={!st?.flaky}
                    />
                    <NumCell
                      value={st?.tookMs != null ? fmtTook(st.tookMs) : DASH}
                    />
                    <NumCell
                      value={r.tokens != null ? compactTokens(r.tokens) : DASH}
                    />
                    <NumCell
                      value={
                        creditsByRun[r.id] != null
                          ? costText(creditsByRun[r.id])
                          : DASH
                      }
                    />
                    {evals.map((e) => {
                      const v = queued ? null : r.scores?.[e.id];
                      return (
                        <NumCell
                          key={e.id}
                          bold
                          value={
                            v == null ? (
                              DASH
                            ) : (
                              <>
                                {`${v}%`}
                                <Change
                                  delta={delta(metrics[`eval:${e.id}`])}
                                  against={vs}
                                />
                              </>
                            )
                          }
                          muted={v == null}
                        />
                      );
                    })}
                    <TableCell>
                      <Typography
                        noWrap
                        sx={{ typography: "s2", color: "text.secondary" }}
                      >
                        {r.startedBy || DASH}
                        {!queued && (
                          <Box component="span" sx={{ color: "text.subtitle" }}>
                            {" · "}
                            {runViaOf(r).label}
                          </Box>
                        )}
                      </Typography>
                    </TableCell>
                    {/* The row's menu, pinned to the card's right edge so it
                        stays in reach while the table scrolls. */}
                    <TableCell
                      padding="none"
                      sx={{
                        position: "sticky",
                        right: 0,
                        width: 0,
                        zIndex: 2,
                      }}
                    >
                      {!trial && !queued && (
                        <RunRowMenu
                          run={r}
                          onDelete={() => {
                            setSelected([r.id]);
                            setDeleting(true);
                          }}
                        />
                      )}
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </Box>
      </Box>

      <ConfirmDialog
        open={deleting}
        onClose={() => setDeleting(false)}
        title={`Delete ${selectedManualOnly.length} run${selectedManualOnly.length === 1 ? "" : "s"}?`}
        content={
          selectedHasTrials
            ? `${selectedManualOnly.length} run${selectedManualOnly.length === 1 ? "" : "s"} will be deleted. ${selected.length - selectedManualOnly.length} epoch run${selected.length - selectedManualOnly.length === 1 ? "" : "s"} will be left alone — they belong to their epoch and go when it does.`
            : selectedQueued && selectedFinished.length === 0
              ? "It hasn't started, so it comes off the queue and there are no results to lose."
              : `Their results go with them, and any baseline or winner measured against them is cleared.${selectedQueued ? " The queued run comes off the queue." : ""}`
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={removeSelected}
            disabled={selectedManualOnly.length === 0}
          >
            Delete
          </Button>
        }
      />

      <AppliedEvalsDrawer
        open={addEvalsOpen}
        onClose={() => setAddEvalsOpen(false)}
        env={env}
        envState={envState}
        patch={patch}
      />

      <WinnerDrawer
        open={pickingWinner}
        onClose={() => setPickingWinner(false)}
        summaries={allSummaries}
        evals={evals}
        /* The winner's run summary reads coverage against the full set. */
        scenarioCount={envState.scenarios.length}
        env={env}
        envState={envState}
        /* Ranked on the environment version in use — none yet says so. */
        currentOnly
        initial={winner?.weights}
        onApply={(w) => {
          patch({ winner: w });
          setPickingWinner(false);
        }}
      />

      <Popover
        open={!!addAnchor}
        anchorEl={addAnchor}
        onClose={() => setAddAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { width: 320, borderRadius: "8px" } } }}
      >
        <Box sx={{ p: 2 }}>
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            Run again
          </Typography>
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", mb: 1.5 }}
          >
            The same scenarios against whatever the agent is now — that is what
            makes the rows comparable.
          </Typography>
          <Stack spacing={0.75} sx={{ mb: 1.75 }}>
            {/* The pairing, quoted at the one moment it is a decision: a run is
                this environment version × this agent version, and that is what
                the result will be attributed to. */}
            <Line
              label="Runs"
              value={
                currentAgentVersion(envState)
                  ? identityOf({
                      agentVersion: currentAgentVersion(envState).label,
                      envVersion: currentEnvVersion(env, envState)?.label,
                    }).label
                  : `no agent connected × ${currentVersionName(env, envState) || "environment —"}`
              }
            />
            <Line
              label="Scenarios"
              value={`${envState.scenarios.length} tasks`}
            />
            {/* Sampling is part of the cost and part of what the next rate
                will mean, so it is quoted before the run, not discovered
                afterwards in a tooltip. */}
            <Line label="Repeats" value="3 per scenario" />
            <Line label="Evals" value={`${envState.evals.length} applied`} />
            {/* Priced with the metering rates, scenarios × repeats, in credits. */}
            <Line
              label="Est. cost"
              value={(() => {
                const e = estimateRunPlan({
                  env,
                  envState,
                  scenarios: envState.scenarios.length,
                  attempts: 3,
                  evals: (envState.evals || [])
                    .map(resolveEval)
                    .filter(Boolean),
                });
                return `≈ ${rangeLabel(e.platform.low, e.platform.high, e.platform.unknown)}`;
              })()}
            />
          </Stack>

          {/* A run with no graders is not a measurement. It still produces
              traces worth reading, and saying so here is cheaper than letting
              someone wait out a run and then find there is no pass rate. */}
          {envState.evals.length === 0 && (
            <Stack
              direction="row"
              spacing={1}
              alignItems="flex-start"
              sx={{
                mb: 1.75,
                px: 1.25,
                py: 1,
                borderRadius: 1,
                bgcolor: "status.warning.bg",
              }}
            >
              <Iconify
                icon="solar:info-circle-bold"
                width={14}
                sx={{ color: "status.warning.fg", flexShrink: 0, mt: "1px" }}
              />
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                No evals are applied, so this run will produce traces but no
                pass rate to compare against the runs above.
              </Typography>
            </Stack>
          )}

          {/* A run whose scenarios were proved against an older world still
              produces numbers; it just cannot claim they rest on a proof. */}
          {staleScenarios(envState.scenarios, env, envState).length > 0 && (
            <Stack
              direction="row"
              spacing={1}
              alignItems="flex-start"
              sx={{
                mb: 1.75,
                px: 1.25,
                py: 1,
                borderRadius: 1,
                bgcolor: "status.warning.bg",
              }}
            >
              <Iconify
                icon="solar:danger-triangle-bold"
                width={14}
                sx={{ color: "status.warning.fg", flexShrink: 0, mt: "1px" }}
              />
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {staleScenarios(envState.scenarios, env, envState).length}{" "}
                scenarios were proved against an older world. Re-prove them on
                the Scenarios step if this run has to stand up.
              </Typography>
            </Stack>
          )}
          {runGroup.candidates.length > 0 && (
            <Box sx={{ mb: 1.75 }}>
              <AlsoRunIn
                variant="inline"
                candidates={runGroup.candidates}
                value={alsoRunIn}
                onChange={setAlsoRunIn}
                agentVersion={currentAgentVersion(envState)?.label}
              />
            </Box>
          )}
          {(() => {
            const groupWith = alsoRunIn.filter((id) =>
              runGroup.candidates.some((c) => c.envId === id && c.ready),
            );
            return (
              <Button
                fullWidth
                variant="contained"
                color="primary"
                size="small"
                onClick={() => {
                  setAddAnchor(null);
                  if (groupWith.length)
                    runGroup.start(groupWith, { trials: 3 });
                  else onStart();
                }}
                startIcon={<Iconify icon="solar:play-bold" width={16} />}
              >
                {groupWith.length
                  ? `Start in ${groupWith.length + 1} environments`
                  : "Start simulation"}
              </Button>
            );
          })()}
        </Box>
      </Popover>
    </Box>
  );
}

RunsSummary.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  onGo: PropTypes.func,
  onStart: PropTypes.func,
};

/* ── run status ─────────────────────────────────────────────────────────
   Where the run is in its life, not how it scored — the pass rates and the
   graders already say that. A dot and its name, as dev's runs table reads. */
const STATUS_ROLE = {
  Finished: "success",
  Running: "info",
  "Stop requested": "info",
  Queued: "neutral",
  /* Stopped by someone or by the spending limit: a grey square. */
  Stopped: "neutral",
  /* Lost to infrastructure, not the agent: Retry picks it up. */
  Interrupted: "danger",
};

/* The cell a run with no value for a column shows. */
const DASH = "-";

/* A number, right-aligned and tabular; a missing one is a muted dash. */
function NumCell({ value, bold, muted }) {
  const empty = value === DASH;
  return (
    <TableCell
      align="right"
      sx={{
        typography: "s2",
        fontWeight: bold ? "fontWeightSemiBold" : "fontWeightMedium",
        color: muted || empty ? "text.subtitle" : "text.primary",
        fontVariantNumeric: "tabular-nums",
      }}
    >
      {value}
    </TableCell>
  );
}
NumCell.propTypes = {
  value: PropTypes.node,
  bold: PropTypes.bool,
  muted: PropTypes.bool,
};

const QUEUED_ID = "demo-queued";

/**
 * Per-row kebab. Overlaid on the right edge of the row on hover.
 *
 * Delete opens the same confirm dialog the multi-select bar uses.
 */
function RunRowMenu({ onDelete }) {
  const [anchor, setAnchor] = useState(null);
  const stop = (e) => {
    e.stopPropagation();
  };
  return (
    <>
      <IconButton
        size="small"
        className="row-menu"
        onClick={(e) => {
          e.stopPropagation();
          setAnchor(e.currentTarget);
        }}
        onMouseDown={stop}
        aria-label="Run actions"
        sx={{
          position: "absolute",
          right: 6,
          top: "50%",
          transform: "translateY(-50%)",
          zIndex: 2,
          bgcolor: "background.paper",
          border: "1px solid",
          borderColor: "divider",
          opacity: anchor ? 1 : 0,
          transition: "opacity .12s ease",
        }}
      >
        <Iconify
          icon="solar:menu-dots-bold"
          width={14}
          sx={{ color: "text.tertiary" }}
        />
      </IconButton>
      <Menu
        anchorEl={anchor}
        open={!!anchor}
        onClose={() => setAnchor(null)}
        onClick={stop}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { minWidth: 240 } } }}
      >
        <MenuItem
          onClick={(e) => {
            stop(e);
            setAnchor(null);
            onDelete();
          }}
          // eslint-disable-next-line no-restricted-syntax -- ds: destructive menu item
          sx={{ typography: "s2", gap: 1, color: "status.danger.fg" }}
        >
          <ListItemIcon sx={{ minWidth: "0 !important", mr: 0 }}>
            <Iconify
              icon="solar:trash-bin-trash-linear"
              width={16}
              sx={{ color: "status.danger.fg" }}
            />
          </ListItemIcon>
          <ListItemText
            primary="Delete run"
            primaryTypographyProps={{
              typography: "s2",
              color: "status.danger.fg",
            }}
          />
        </MenuItem>
      </Menu>
    </>
  );
}
RunRowMenu.propTypes = {
  run: PropTypes.object,
  onDelete: PropTypes.func,
};

function StatusCell({ status, unfinished, improvements, onOpenImprovements }) {
  const n = improvements?.length || 0;
  const latest = improvements?.[0];
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 0.75,
        minWidth: 0,
        pr: 1,
      }}
    >
      {status === "Stopped" ? (
        /* Grey and square, so it never reads as Finished. */
        <Box
          component="span"
          sx={{ display: "inline-flex", alignItems: "center", gap: 0.75 }}
        >
          <Box
            component="span"
            sx={{
              width: 8,
              height: 8,
              borderRadius: "1px",
              flexShrink: 0,
              bgcolor: (t) => statusColors(t, "neutral").solid,
            }}
          />
          <Typography
            component="span"
            noWrap
            sx={{ typography: "s3", color: "text.secondary" }}
          >
            {status}
          </Typography>
        </Box>
      ) : (
        <StatusBadge
          variant="dot"
          status={status}
          label={status}
          role={
            /* Finished, but some calls never got to the end: amber, as dev. */
            status === "Finished" && unfinished
              ? "warning"
              : STATUS_ROLE[status] || "neutral"
          }
        />
      )}
      {unfinished && (
        <Tooltip
          arrow
          title={`${unfinished.count} of ${unfinished.total} calls didn't finish`}
        >
          <Box
            component="span"
            sx={{
              display: "inline-flex",
              alignItems: "center",
              gap: 0.25,
              flexShrink: 0,
              typography: "s3",
              fontWeight: 600,
              color: "status.warning.fg",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            <Iconify icon="solar:danger-triangle-linear" width={14} />
            {unfinished.count}
          </Box>
        </Tooltip>
      )}
      {/* Improvements started from this run — they open on its own tab. */}
      {n > 0 && (
        <Tooltip
          arrow
          title={`${n} ${n === 1 ? "epoch" : "epochs"} from this run${latest?.status?.label ? ` · latest ${latest.status.label.toLowerCase()}` : ""}. ${n === 1 ? "Opens it." : "Opens the environment's Epochs tab."}`}
        >
          <ButtonBase
            onClick={(e) => {
              e.stopPropagation();
              onOpenImprovements();
            }}
            aria-label={`${n} epochs from this run`}
            sx={{
              gap: 0.375,
              px: 0.5,
              height: 22,
              borderRadius: "4px",
              typography: "s3",
              fontVariantNumeric: "tabular-nums",
              color: "text.secondary",
              flexShrink: 0,
              "&:hover": { bgcolor: "action.hover", color: "text.primary" },
            }}
          >
            {`${n} ${n === 1 ? "epoch" : "epochs"}`}
          </ButtonBase>
        </Tooltip>
      )}
    </Box>
  );
}
StatusCell.propTypes = {
  status: PropTypes.string,
  unfinished: PropTypes.shape({
    count: PropTypes.number,
    total: PropTypes.number,
  }),
  improvements: PropTypes.array,
  onOpenImprovements: PropTypes.func,
};

/* A run's env pairing and timestamp — the part of its name that gives way,
   with an ellipsis and the full text on hover, when the column is narrow. */
function RunDetail({ text, improvement }) {
  return (
    <Tooltip
      arrow
      title={[improvement && `From ${improvement.name}`, text]
        .filter(Boolean)
        .join(" · ")}
      placement="top-start"
    >
      <Typography
        noWrap
        sx={{
          typography: "s3",
          color: "text.tertiary",
          minWidth: 0,
          flex: "0 1 auto",
          overflow: "hidden",
          textOverflow: "ellipsis",
        }}
      >
        {/* The improvement that produced the run leads, and links to it. */}
        {improvement && (
          <>
            <FromImprovement improvement={improvement} />
            {" · "}
          </>
        )}
        {text}
      </Typography>
    </Tooltip>
  );
}
RunDetail.propTypes = { text: PropTypes.string, improvement: PropTypes.object };

/** A legend key: the eval's colour as a dot. */
function LegendDot({ color }) {
  return (
    <Box
      sx={{
        width: 8,
        height: 8,
        borderRadius: "50%",
        bgcolor: color,
        flexShrink: 0,
      }}
    />
  );
}
LegendDot.propTypes = { color: PropTypes.string };

function Line({ label, value }) {
  return (
    <Stack direction="row" alignItems="center" spacing={1}>
      <Typography sx={{ typography: "s3", color: "text.tertiary", flex: 1 }}>
        {label}
      </Typography>
      <Typography sx={{ typography: "s3", fontWeight: 600 }}>
        {value}
      </Typography>
    </Stack>
  );
}
Line.propTypes = { label: PropTypes.string, value: PropTypes.string };

/* ── the newer columns ─────────────────────────────────────────────────────
   Read from the run's tasks (runCompare): scenario pass is the share of
   scenarios that passed a majority of their repeats; the old Pass column,
   every repeat counted, is now headed Call pass. */
const fmtTook = (ms) => {
  if (ms == null) return "—";
  const m = Math.round(ms / 60000);
  if (m < 1) return `${Math.max(1, Math.round(ms / 1000))}s`;
  return m < 60 ? `${m}m` : `${Math.floor(m / 60)}h ${m % 60}m`;
};
const statsOf = (r) => (r?.finishedAt ? r.stats || runStatsOf(r) : null);

/* What the run was charged, in credits — the same number as its Cost tab.
   The agent's own model cost is billed to the customer's key and never
   mixed into it. */
const costText = (credits) =>
  credits == null ? "—" : `${Math.round(credits).toLocaleString()} credits`;

/* A count against the same count in another run: lower is better. */
const countDelta = (now, before) =>
  now == null || before == null
    ? null
    : now === before
      ? { flat: true }
      : {
          text: `${Math.abs(now - before)}`,
          up: now > before,
          better: now < before,
        };

/* "65%  37/57" — the rate, the fraction it came from, and how it moved on
   the scenarios both runs measured (grey inside the noise). */
function ScenarioPassCell({ r, st, against }) {
  const d =
    st && against && against.id !== r.id
      ? statsDeltaOf(st, statsOf(against))
      : null;
  const vs = againstName(against);
  const delta =
    d &&
    (d.pts === 0
      ? { flat: true }
      : {
          text: `${Math.abs(d.pts)} pts`,
          up: d.pts > 0,
          better: d.pts > 0,
          muted: d.within,
        });
  const onlySome = r.kind === "trial" && r.partial;
  return (
    <NumCell
      bold
      value={
        st?.measured ? (
          <>
            <Tooltip
              arrow
              disableHoverListener={!d && !onlySome}
              title={[
                onlySome
                  ? "Target scenarios only — held-back scenarios are checked on the change it picks."
                  : null,
                d
                  ? `Two runs of that size differ by up to ±${d.noise} pts by chance (95%)${d.within ? ", so this is within noise." : "."}`
                  : null,
              ]
                .filter(Boolean)
                .join(" ")}
            >
              <span>{`${st.scenarioRate}%`}</span>
            </Tooltip>
            <Typography
              component="span"
              sx={{ typography: "s3", color: "text.secondary", ml: 0.5 }}
            >{`${st.scenarioPassed}/${st.measured}`}</Typography>
            <Change delta={delta} against={vs} />
          </>
        ) : (
          DASH
        )
      }
    />
  );
}
ScenarioPassCell.propTypes = {
  r: PropTypes.object,
  st: PropTypes.object,
  against: PropTypes.object,
};

/* Call pass — every repeat counted, from the same stats as the other
   columns; the change is the difference of the two numbers shown. */
function CallPassCell({ r, st, against }) {
  const was = against && against.id !== r.id ? statsOf(against) : null;
  const rate = (x) => (x?.callRate != null ? Math.round(x.callRate) : null);
  const now = rate(st) ?? (r.passRate != null ? Math.round(r.passRate) : null);
  if (now == null || !r.finishedAt) return <NumCell value={DASH} />;
  const before = was ? rate(was) : null;
  const pts = before == null ? null : now - before;
  return (
    <NumCell
      bold
      value={
        <>
          {`${now}%`}
          <Change
            delta={
              pts == null || pts === 0
                ? null
                : calm(
                    {
                      text: `${Math.abs(pts)} pts`,
                      up: pts > 0,
                      better: pts > 0,
                    },
                    r,
                    against,
                  )
            }
            against={againstName(against)}
          />
        </>
      }
    />
  );
}
CallPassCell.propTypes = {
  r: PropTypes.object,
  st: PropTypes.object,
  against: PropTypes.object,
};
