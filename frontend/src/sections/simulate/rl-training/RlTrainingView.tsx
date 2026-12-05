import { useCallback, useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";

import { useMyEnvironments } from "src/api/simulate-environments/environments";
import { useEnvironmentVersions } from "src/api/simulate-environments/versions";
import CodeBlock from "src/components/code-block";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import MetricStrip from "src/components/metric-strip";
import PageHeader from "src/components/page-header";
import { CustomTabs } from "src/components/tabs/tabs";
import { paths } from "src/routes/paths";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import JourneyRail from "./components/JourneyRail";
import PrototypeBanner from "./components/PrototypeBanner";
import { Sparkline } from "./components/RewardChart";
import { useRlSessionFacts } from "./rlApi";
import type { RlLockedVersion } from "./rlContext";
import { hasOwnAgent, isVoiceRow, nextStepFor, type RlEnvRow } from "./rlLogic";
import { routeFor } from "./rlRoute";
import { RL_COPY, RL_ROUTES } from "./rlTraining.constants";
import type { RlRun } from "./rlTypes";
import { useRlJourneyStore } from "./useRlJourneyStore";

const pct = (n: number | null | undefined) => (n == null ? "-" : `${Math.round(n * 100)}%`);
const num = new Intl.NumberFormat("en-US");

// One page of the newest environments; each visible row reads its own lock.
const PAGE = 25;

type ListRow = RlEnvRow & { agent?: { name?: string } | null };

function wayLabel(row: ListRow) {
  if (isVoiceRow(row)) return "Voice: not yet";
  // The list row carries the agent, not its source, so an agent's way is checked on the tab.
  const fit = routeFor({ id: row.id, surface: row.agentType, testSubject: hasOwnAgent(row.agent) ? { id: "agent" } : null });
  return fit.recommended ? RL_ROUTES[fit.recommended].label : "Depends on the agent's source";
}

const isBuilt = (row: ListRow) => !row.design && !["building", "reading", "awaiting_approval", "failed", "cancelled"].includes(String(row.status ?? ""));

function EnvRow({ row, onLocked }: { row: ListRow; onLocked: (id: string, locked: boolean | null) => void }) {
  const navigate = useNavigate();
  const built = isBuilt(row) && !isVoiceRow(row);
  const versions = useEnvironmentVersions(row.id, { enabled: built });
  const lockedVersions = ((versions.data as { lockedVersions?: RlLockedVersion[] } | undefined)?.lockedVersions ?? []) as RlLockedVersion[];
  const lock = lockedVersions.find((v) => !v.unlockedAt) ?? null;
  // Versioning off answers 404: no lock, not "loading".
  const lockKnown = !built || versions.isError || Boolean(versions.data);
  const journey = useRlJourneyStore((s) => s.byEnv[row.id]);
  const session = useRlSessionFacts().factsFor(row.id);
  const fit = routeFor({ id: row.id, surface: row.agentType, testSubject: hasOwnAgent(row.agent) ? { id: "agent" } : null });
  const next = nextStepFor(row, {
    locked: lockKnown ? Boolean(lock) : null,
    routeReady: Boolean(journey?.routeConfirmed) || fit.recommended != null,
    // Only tries the page can confirm: a live try is a run, confirmed on the tab.
    hasTry: session.hasTry,
    keyMade: session.keyMade,
    firstAttempt: session.firstAttempt,
  });
  useEffect(() => {
    onLocked(row.id, lockKnown ? Boolean(lock) : null);
  }, [row.id, lockKnown, lock, onLocked]);

  const open = () => {
    const base = paths.dashboard.simulate.environments.workspaceTab(row.id, "rl");
    navigate(next.kind === "step" ? `${base}&stage=${next.stage}` : base);
  };

  return (
    <TableRow hover onClick={open} sx={{ height: ROW_HEIGHT.default, cursor: "pointer" }} data-testid={`rl-env-${row.id}`}>
      <TableCell sx={{ maxWidth: 300 }}>
        <Typography noWrap sx={{ typography: "s1", fontWeight: 500 }}>
          {row.name || "Untitled environment"}
        </Typography>
        {row.domain && (
          <Typography noWrap sx={{ typography: "s3", color: "text.tertiary" }}>
            {row.domain}
          </Typography>
        )}
      </TableCell>
      <TableCell sx={{ maxWidth: 200 }}>
        <Typography noWrap sx={{ typography: "s1", color: hasOwnAgent(row.agent) ? "text.primary" : "text.secondary" }}>
          {hasOwnAgent(row.agent) ? row.agent?.name || "Agent" : "None: bring your own"}
        </Typography>
      </TableCell>
      <TableCell>{wayLabel(row)}</TableCell>
      <TableCell align="right">{row.scenarios ?? "-"}</TableCell>
      <TableCell sx={{ whiteSpace: "nowrap" }}>
        {!built ? "-" : !lockKnown ? "…" : lock ? `Lock ${lock.label} · ${lock.train} / ${lock.test}` : "Not locked"}
      </TableCell>
      <TableCell data-testid={`rl-next-${row.id}`}>
        <Typography sx={{ typography: "s1", color: next.kind === "step" ? "text.primary" : "text.secondary" }}>{next.label}</Typography>
      </TableCell>
      <TableCell sx={{ color: "text.secondary", whiteSpace: "nowrap" }}>
        <Stack direction="row" spacing={0.75} alignItems="center">
          <span>{session.firstAttempt ? "2 min ago" : "Never"}</span>
        </Stack>
      </TableCell>
    </TableRow>
  );
}

type RunRow = RlRun & { envId: string; envName: string; way: string };

export default function RlTrainingView() {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const view = params.get("view") === "runs" ? "runs" : "environments";
  const forced = params.get("state");
  const { data, isLoading, error, refetch } = useMyEnvironments({ page: 0, pageSize: PAGE });
  const rows: ListRow[] = forced === "empty" ? [] : ((data?.rows ?? []) as ListRow[]);
  const session = useRlSessionFacts();
  const [locks, setLocks] = useState<Record<string, boolean | null>>({});
  const onLocked = useCallback((id: string, locked: boolean | null) => setLocks((m) => (m[id] === locked ? m : { ...m, [id]: locked })), []);

  // Live: chat, built and locked.
  const ready = rows.filter((r) => !isVoiceRow(r) && isBuilt(r) && locks[r.id]).length;
  const runs: RunRow[] = rows.flatMap((row) =>
    session.runsFor(row.id).map((r) => ({ ...r, id: `${row.id}-${r.id}`, envId: row.id, envName: row.name || "Untitled environment", way: wayLabel(row) })),
  );
  const active = runs.filter((r) => r.status === "training");
  const attempts = runs.reduce((s, r) => s + r.attempts, 0);
  const notScored = runs.reduce((s, r) => s + r.notScored, 0);
  const credits = runs.reduce((s, r) => s + r.credits, 0);

  const setView = (v: string) =>
    setParams(
      (prev) => {
        const p = new URLSearchParams(prev);
        if (v === "environments") p.delete("view");
        else p.set("view", v);
        return p;
      },
      { replace: true },
    );

  let content;
  if (forced === "loading" || isLoading) content = <ContentSkeleton rows={6} />;
  else if (forced === "error" || error)
    content = <ErrorState title="Couldn't load your environments" detail="Try again in a moment." onRetry={() => refetch()} />;
  else if (!rows.length)
    content = (
      <EmptyState
        icon="solar:cpu-bolt-linear"
        title="Train your AI on an environment"
        description="Start with a ready-made environment, or build one from your agent. Then your trainer practises on its tasks, and Future AGI grades every attempt."
        action={
          <Button variant="contained" color="primary" size="small" onClick={() => navigate(paths.dashboard.simulate.environments.templates)}>
            Start with a ready-made environment
          </Button>
        }
        secondaryAction={
          <Button variant="outlined" color="inherit" size="small" onClick={() => navigate(`${paths.dashboard.simulate.environments.root}?build=`)}>
            Or build one from your agent
          </Button>
        }
      />
    );
  else if (view === "runs")
    content = runs.length ? (
      <Box sx={{ overflowX: "auto" }}>
        <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 1 }}>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>Training runs come from the run name your trainer sends.</Typography>
        </Stack>
        <Table size="small" aria-label="Training runs">
          <TableHead>
            <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
              <TableCell>Run</TableCell>
              <TableCell>Environment</TableCell>
              <TableCell>Way to connect</TableCell>
              <TableCell>Share passing</TableCell>
              <TableCell align="right">Attempts</TableCell>
              <TableCell align="right">Not scored</TableCell>
              <TableCell align="right">Credits</TableCell>
              <TableCell>Exam</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {runs.map((r) => {
              const last = [...r.passByRound].reverse().find((v) => v != null) ?? null;
              return (
                <TableRow
                  key={r.id}
                  hover
                  onClick={() => navigate(`${paths.dashboard.simulate.environments.workspaceTab(r.envId, "rl")}&stage=results`)}
                  sx={{ height: ROW_HEIGHT.default, cursor: "pointer" }}
                >
                  <TableCell>{r.name}</TableCell>
                  <TableCell>{r.envName}</TableCell>
                  <TableCell>{r.way}</TableCell>
                  <TableCell>
                    <Stack direction="row" spacing={1} alignItems="center">
                      <Sparkline values={r.passByRound} />
                      <Typography sx={{ typography: "s1", fontVariantNumeric: "tabular-nums" }}>{pct(last)}</Typography>
                    </Stack>
                  </TableCell>
                  <TableCell align="right">{num.format(r.attempts)}</TableCell>
                  <TableCell align="right">{num.format(r.notScored)}</TableCell>
                  <TableCell align="right">{num.format(Math.round(r.credits))}</TableCell>
                  <TableCell>
                    {r.exam ? (
                      `${r.exam.trained >= r.exam.baseline ? "+" : ""}${Math.round((r.exam.trained - r.exam.baseline) * 100)} points`
                    ) : (
                      <Typography sx={{ typography: "s1", color: "text.tertiary" }}>Not run</Typography>
                    )}
                  </TableCell>
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      </Box>
    ) : (
      <EmptyState
        variant="no-results"
        icon="solar:graph-up-linear"
        title="No training runs yet"
        description="A run appears when your trainer sends a run name (step 7)."
      />
    );
  else
    content = (
      <Box sx={{ overflowX: "auto" }}>
        <Table size="small" aria-label="Environments for RL training">
          <TableHead>
            <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
              <TableCell>Environment</TableCell>
              <TableCell>Agent</TableCell>
              <TableCell>Way to connect</TableCell>
              <TableCell align="right">Scenarios</TableCell>
              <TableCell>Lock</TableCell>
              <TableCell>Next step</TableCell>
              <TableCell>Last attempt</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((row) => (
              <EnvRow key={row.id} row={row} onLocked={onLocked} />
            ))}
          </TableBody>
        </Table>
      </Box>
    );

  return (
    <Box sx={{ px: 3, py: 2.5 }} data-testid="rl-training-page">
      <PageHeader title="RL training" description={RL_COPY.gloss} />
      <Stack spacing={2}>
        <Box>
          <Typography sx={{ typography: "m3", mb: 0.75 }}>The nine steps, and where each happens</Typography>
          <JourneyRail compact />
        </Box>
        <PrototypeBanner />
        {rows.length > 0 && (
          <Stack spacing={0.75}>
            <MetricStrip wrap items={[{ label: "Environments ready to train", value: num.format(ready), hint: "Chat, built and locked" }]} />
            {runs.length > 0 && (
              <Stack direction="row" spacing={1} alignItems="center">
                <MetricStrip
                  wrap
                  items={[
                    { label: "Active training runs", value: num.format(active.length) },
                    { label: "Attempts graded", value: num.format(attempts - notScored) },
                    { label: "Not scored", value: attempts ? pct(notScored / attempts) : "-", hint: "Never counted as a fail" },
                    { label: "Credits used", value: num.format(Math.round(credits)) },
                  ]}
                />
              </Stack>
            )}
          </Stack>
        )}
        <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }}>
          <CustomTabs value={view} onChange={(_: unknown, v: string) => setView(v)} sx={{ boxShadow: "none" }}>
            <Tab value="environments" label="Environments" />
            <Tab value="runs" label={`Training runs${runs.length ? ` (${runs.length})` : ""}`} />
          </CustomTabs>
        </Box>
        {content}
        {view === "environments" && (data?.total ?? 0) > rows.length && rows.length > 0 && (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {`Showing your ${rows.length} newest environments of ${num.format(data?.total ?? 0)}.`}
          </Typography>
        )}
        <Box>
          <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 0.5 }}>
            <Iconify icon="solar:code-square-linear" width={14} sx={{ color: "text.secondary" }} />
            <Typography sx={{ typography: "m3" }}>{RL_COPY.fromTerminal}</Typography>
          </Stack>
          <CodeBlock code="fagi sim env list" ariaLabel="Copy fagi sim env list" />
        </Box>
      </Stack>
    </Box>
  );
}
