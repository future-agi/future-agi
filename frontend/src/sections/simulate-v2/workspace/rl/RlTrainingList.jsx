import { Fragment, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import PageHeader from "src/components/page-header";
import StatusBadge from "src/components/status-badge/StatusBadge";
import GroupHeaderLabel from "src/pages/dashboard/error-feed/components/GroupHeaderLabel";
import { paths } from "src/routes/paths";
import { clickable, focusRing } from "../../components/clickable";
import { envLabelOf } from "../../_mock/envVersionKinds";
import { isRlEnv } from "../../_mock/release";
import { rlOverviewRowOf } from "../../_mock/rlOverview";
import { RL_WAYS, rlRunsOf, testResultsOf } from "../../_mock/rlRuns";
import { useSimStore } from "../../store";
import { TestCell } from "./RlRunsTable";
import {
  CELL_SX,
  NUM_SX,
  TABLE_SX,
  dateText,
  dateTimeText,
  pctText,
} from "./rlFormat";

const COLS = 7;

/*
  RL training under Simulate: every training run, grouped by environment the
  way Epochs groups epochs. A group header opens the environment's Training
  runs; a run row opens that run. An environment with no runs yet keeps one
  quiet row with its next step.
*/
export default function RlTrainingList() {
  const { state } = useSimStore();
  const navigate = useNavigate();
  /* Runs arrive and finish on a clock, so the page follows it. */
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 30000);
    return () => clearInterval(t);
  }, []);
  const [closed, setClosed] = useState(() => new Set());
  const toggle = (id) =>
    setClosed((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const groups = useMemo(
    () =>
      (state.myEnvironments || [])
        .filter(isRlEnv)
        .map((env) => {
          const envState = state.byEnv[env.id];
          const runs = rlRunsOf(env, envState, now)
            .slice()
            .sort((a, b) => Date.parse(b.startedAt) - Date.parse(a.startedAt));
          const tests = testResultsOf(env, envState, runs, now);
          const overview = rlOverviewRowOf(env, envState, now);
          const newest = runs[0] ? Date.parse(runs[0].startedAt) : 0;
          return { env, envState, runs, tests, overview, newest };
        })
        /* Like Epochs: the environment with the newest run leads. */
        .sort((a, b) => b.newest - a.newest),
    [state.myEnvironments, state.byEnv, now],
  );

  const envPath = (envId) =>
    paths.dashboard.simulate.environmentStep(envId, "rl-training");
  const runCount = groups.reduce((n, g) => n + g.runs.length, 0);

  return (
    <Box sx={{ p: 2 }}>
      <PageHeader
        sx={{ mb: 1.5 }}
        title="RL training"
        description="Every training run across your environments."
      />
      {groups.length === 0 ? (
        <Box
          sx={{
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
            minHeight: 96,
            display: "grid",
            placeItems: "center",
          }}
        >
          <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
            No chat environments yet
          </Typography>
        </Box>
      ) : (
        <Box sx={{ overflowX: "auto" }}>
          <Table size="small" sx={TABLE_SX} aria-label={`${runCount} runs`}>
            <TableHead>
              <TableRow>
                <TableCell>Run</TableCell>
                <TableCell>Trains on</TableCell>
                <TableCell>Started</TableCell>
                <TableCell sx={{ textAlign: "right" }}>Attempts</TableCell>
                <TableCell sx={{ textAlign: "right" }}>
                  Training score
                </TableCell>
                <TableCell>Held-out score</TableCell>
                <TableCell>Status</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {groups.map(({ env, envState, runs, tests, overview }) => {
                const open = !closed.has(env.id);
                const lock = overview.lockedAt
                  ? `${envLabelOf(env, envState, overview.lockedVersion)} · locked ${dateText(overview.lockedAt)}`
                  : "Not locked";
                return (
                  <Fragment key={env.id}>
                    {/* The group row folds its group; the name opens the
                        environment's Training runs. */}
                    <TableRow
                      {...clickable(() => toggle(env.id), {
                        label: `${open ? "Collapse" : "Expand"} ${env.name}`,
                        expanded: open,
                      })}
                      sx={{ cursor: "pointer", ...focusRing }}
                    >
                      <TableCell colSpan={COLS} sx={{ py: 1 }}>
                        <GroupHeaderLabel
                          name={env.name}
                          count={runs.length}
                          noun={["run", "runs"]}
                          openHint="Open its training runs"
                          onOpen={() => navigate(envPath(env.id))}
                          open={open}
                          onToggle={() => toggle(env.id)}
                        />
                      </TableCell>
                    </TableRow>
                    {open && runs.length === 0 && (
                      <TableRow
                        hover
                        {...clickable(() => navigate(envPath(env.id)), {
                          label: `Open RL training for ${env.name}`,
                        })}
                        sx={{ cursor: "pointer", ...focusRing }}
                      >
                        <TableCell colSpan={COLS} sx={{ ...CELL_SX, pl: 4.5 }}>
                          <Box component="span" sx={{ color: "text.tertiary" }}>
                            {`No runs yet · ${lock} · Next step: `}
                          </Box>
                          <Box component="span" sx={{ color: "text.primary" }}>
                            {overview.next}
                          </Box>
                        </TableCell>
                      </TableRow>
                    )}
                    {open &&
                      runs.map((r) => {
                        const test = tests.find((t) => t.run.id === r.id);
                        return (
                          <TableRow
                            key={r.id}
                            hover
                            {...clickable(
                              () =>
                                navigate(
                                  `${envPath(env.id)}?rlRun=${encodeURIComponent(r.id)}`,
                                ),
                              { label: `Open ${r.name}` },
                            )}
                            sx={{ cursor: "pointer", ...focusRing }}
                          >
                            <TableCell sx={{ whiteSpace: "nowrap", pl: 4.5 }}>
                              <Stack
                                direction="row"
                                alignItems="baseline"
                                spacing={0.75}
                              >
                                <Typography
                                  sx={{
                                    typography: "s2",
                                    fontWeight: 500,
                                    color: "text.primary",
                                  }}
                                >
                                  {r.name}
                                </Typography>
                                <Typography
                                  sx={{
                                    typography: "s3",
                                    color: "text.tertiary",
                                  }}
                                >
                                  {RL_WAYS[r.way]}
                                </Typography>
                              </Stack>
                            </TableCell>
                            <TableCell
                              sx={{ ...CELL_SX, whiteSpace: "nowrap" }}
                            >
                              {lock}
                            </TableCell>
                            <Tooltip arrow title={dateTimeText(r.startedAt)}>
                              <TableCell
                                sx={{ ...CELL_SX, whiteSpace: "nowrap" }}
                              >
                                {dateText(r.startedAt)}
                              </TableCell>
                            </Tooltip>
                            <TableCell
                              sx={{ ...NUM_SX, color: "text.secondary" }}
                            >
                              {r.attemptCount.toLocaleString()}
                            </TableCell>
                            <TableCell
                              sx={{ ...NUM_SX, color: "text.secondary" }}
                            >
                              <Box
                                component="span"
                                sx={{ color: "text.primary" }}
                              >
                                {pctText(r.passRate)}
                              </Box>
                              <Typography
                                component="span"
                                sx={{
                                  typography: "s3",
                                  color: "text.tertiary",
                                  ml: 0.75,
                                }}
                              >
                                {`${r.passed}/${r.scored}`}
                              </Typography>
                            </TableCell>
                            <TableCell
                              sx={{ ...CELL_SX, whiteSpace: "nowrap" }}
                            >
                              {test && <TestCell test={test} now={now} />}
                            </TableCell>
                            <TableCell>
                              <StatusBadge status={r.status} label={r.status} />
                            </TableCell>
                          </TableRow>
                        );
                      })}
                  </Fragment>
                );
              })}
            </TableBody>
          </Table>
        </Box>
      )}
    </Box>
  );
}
