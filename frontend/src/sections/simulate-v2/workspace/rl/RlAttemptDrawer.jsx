import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Box,
  IconButton,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { CustomTabs } from "src/components/tabs/tabs";
import SideDrawer from "../../components/SideDrawer";
import LogViewer from "../../components/logs/LogViewer";
import { runLogOf, trialLogOf } from "../../_mock/sandboxLogs";
import { attemptLogInputsOf, replayOf } from "../../_mock/rlRuns";
import { attemptFilesOf } from "../../_mock/rlBrowser";
import RlReplay from "./RlReplay";
import { CELL_SX, NUM_SX, TABLE_SX } from "./rlFormat";
import { TextLink } from "./RlParts";
import { RL_ATTEMPT_COPY, RL_RESULT_COLOR, RL_RUN_VIEW_COPY } from "./rlCopy";

const resultOf = (a) =>
  a.status === "Cancelled"
    ? "cancelled"
    : a.reward === 1
      ? "passed"
      : a.reward === 0
        ? "failed"
        : "not_scored";

// What the attempt scored and why, above the replay, as dev's drawer.
function AttemptResult({ attempt }) {
  const result = resultOf(attempt);
  const rule = attempt.failedRule;
  const state =
    result === "failed"
      ? {
          icon: "solar:close-circle-linear",
          label: RL_ATTEMPT_COPY.notMet,
          color: "status.danger.fg",
        }
      : result === "passed"
        ? {
            icon: "solar:check-circle-linear",
            label: RL_ATTEMPT_COPY.met,
            color: "text.secondary",
          }
        : {
            icon: "solar:minus-circle-linear",
            label: RL_ATTEMPT_COPY.notChecked,
            color: "text.tertiary",
          };
  return (
    <Stack spacing={0.75} sx={{ mb: 2 }}>
      <Typography
        sx={{
          typography: "s1",
          fontWeight: 600,
          color: RL_RESULT_COLOR[result],
        }}
      >
        {RL_RUN_VIEW_COPY.attempts.results[result]}
      </Typography>
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        {attempt.failure || RL_ATTEMPT_COPY.noReason}
      </Typography>
      {rule && (
        <Stack direction="row" alignItems="center" spacing={0.75}>
          <Iconify
            icon={state.icon}
            width={14}
            sx={{ color: state.color, flexShrink: 0 }}
          />
          <Typography noWrap sx={{ typography: "s2", minWidth: 0, flex: 1 }}>
            {rule}
          </Typography>
          <Typography
            sx={{ typography: "s3", color: state.color, flexShrink: 0 }}
          >
            {state.label}
          </Typography>
        </Stack>
      )}
    </Stack>
  );
}
AttemptResult.propTypes = { attempt: PropTypes.object.isRequired };

const MONO = { fontFamily: "monospace", typography: "s3" };

/* One attempt: the replay step by step, its logs, and the files it left
   behind (a browser attempt's screenshots and downloads; chat has none, so
   the tab only shows when there are files). */
export default function RlAttemptDrawer({
  env,
  envState,
  run,
  attempt,
  onClose,
}) {
  const [tabPicked, setTab] = useState("replay");
  /* A screenshot's "Show step" opens the replay on that step. */
  const [stepAt, setStepAt] = useState(null);
  const files = useMemo(
    () => attemptFilesOf(env, run, attempt),
    [env, run, attempt],
  );
  const tab = tabPicked === "files" && !files.length ? "replay" : tabPicked;
  /* Another attempt opens on its own first view. */
  useEffect(() => {
    setStepAt(null);
  }, [attempt?.id]);
  const replay = useMemo(
    () => (attempt ? replayOf(env, run, attempt) : null),
    [env, run, attempt],
  );
  const trialLog = useMemo(() => {
    if (!attempt) return null;
    const { run: r, tasks } = attemptLogInputsOf(run, attempt, env);
    return trialLogOf(
      runLogOf({ run: r, agent: null, tasks, tools: env?.tools }),
      attempt.id,
      0,
    );
  }, [env, run, attempt]);
  return (
    <SideDrawer open={!!attempt} onClose={onClose} width={640}>
      {attempt && replay && (
        <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{
              px: 2.5,
              py: 1.75,
              borderBottom: 1,
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Box flex={1} minWidth={0}>
              <Typography noWrap sx={{ typography: "m1", fontWeight: 600 }}>
                {attempt.title}
              </Typography>
              <Typography
                noWrap
                sx={{ typography: "s1", color: "text.tertiary" }}
              >
                {RL_ATTEMPT_COPY.subtitle({
                  round: attempt.round,
                  checkpoint: run.untagged ? null : run.name,
                  number: attempt.n,
                })}
              </Typography>
            </Box>
            <IconButton size="small" onClick={onClose} aria-label="Close">
              <Iconify icon="solar:close-linear" width={14} />
            </IconButton>
          </Stack>
          <CustomTabs
            value={tab}
            onChange={(_, v) => setTab(v)}
            sx={{ px: 2.5, flexShrink: 0 }}
          >
            <Tab value="replay" label="Replay" />
            <Tab value="logs" label="Logs" />
            {files.length > 0 && (
              <Tab value="files" label={`Files · ${files.length}`} />
            )}
          </CustomTabs>
          <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
            {tab === "replay" && <AttemptResult attempt={attempt} />}
            {tab === "replay" && (
              <RlReplay
                env={env}
                envState={envState}
                replay={replay}
                keyId={attempt.id}
                startAt={stepAt ?? undefined}
              />
            )}
            {tab === "logs" &&
              (trialLog ? (
                <LogViewer log={trialLog} hideFacts compact />
              ) : (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  No log for this attempt.
                </Typography>
              ))}
            {tab === "files" && (
              <Table size="small" sx={TABLE_SX}>
                <TableHead>
                  <TableRow>
                    <TableCell>File</TableCell>
                    <TableCell>Kind</TableCell>
                    <TableCell sx={{ textAlign: "right" }}>Step</TableCell>
                    <TableCell sx={{ textAlign: "right" }}>Size</TableCell>
                    <TableCell />
                  </TableRow>
                </TableHead>
                <TableBody>
                  {files.map((f) => (
                    <TableRow key={f.name}>
                      <TableCell sx={{ ...MONO, color: "text.primary" }}>
                        {f.name}
                      </TableCell>
                      <TableCell sx={{ ...CELL_SX, whiteSpace: "nowrap" }}>
                        {f.kind}
                      </TableCell>
                      <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                        {f.step}
                      </TableCell>
                      <TableCell sx={{ ...NUM_SX, color: "text.secondary" }}>
                        {`${f.kb} KB`}
                      </TableCell>
                      <TableCell sx={{ textAlign: "right" }}>
                        <TextLink
                          onClick={() => {
                            setStepAt(f.step - 1);
                            setTab("replay");
                          }}
                          sx={{ typography: "s3" }}
                        >
                          Show step
                        </TextLink>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </Box>
        </Box>
      )}
    </SideDrawer>
  );
}
RlAttemptDrawer.propTypes = {
  env: PropTypes.object,
  envState: PropTypes.object,
  run: PropTypes.object,
  attempt: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};
