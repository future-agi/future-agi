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
import { attemptLogInputsOf, replayOf, rewardTextOf } from "../../_mock/rlRuns";
import { attemptFilesOf, rlControlOf } from "../../_mock/rlBrowser";
import { RlBrowserReplay } from "./RlBrowserParts";
import { CELL_SX, NUM_SX, TABLE_SX } from "./rlFormat";
import { TextLink } from "./RlParts";

const WHO = { customer: "Customer", tool: "Tool", model: "Model" };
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
    return trialLogOf(runLogOf({ run: r, agent: null, tasks }), attempt.id, 0);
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
              <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
                {`${attempt.kind === "try" ? "Try" : `Attempt ${attempt.n}`} · ${attempt.title}`}
              </Typography>
              <Typography
                noWrap
                sx={{ typography: "s2", color: "text.secondary" }}
              >
                {`${attempt.kind === "try" ? "try" : "train"} · ${attempt.reward == null ? "not scored" : `reward ${attempt.reward}`} · ${replay.steps.length - 1} steps`}
              </Typography>
            </Box>
            <IconButton size="small" onClick={onClose} aria-label="Close">
              <Iconify icon="solar:close-linear" width={20} />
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
            {tab === "replay" && replay.browser && (
              <RlBrowserReplay
                key={`${attempt.id}:${stepAt}`}
                replay={replay}
                control={rlControlOf(env, envState)}
                startAt={stepAt ?? undefined}
              />
            )}
            {tab === "replay" && !replay.browser && (
              <Table size="small" sx={TABLE_SX}>
                <TableHead>
                  <TableRow>
                    <TableCell sx={{ width: 32 }}>#</TableCell>
                    <TableCell sx={{ width: 84 }}>Who</TableCell>
                    <TableCell>Step</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {replay.steps.map((s) => {
                    const result = s.who === "result";
                    const bad = s.failing || (result && s.reward === 0);
                    return (
                      <TableRow
                        key={s.n}
                        sx={{ "& td": { verticalAlign: "top", py: 0.5 } }}
                      >
                        <TableCell
                          sx={{
                            typography: "s3",
                            color: "text.tertiary",
                            fontVariantNumeric: "tabular-nums",
                          }}
                        >
                          {s.n}
                        </TableCell>
                        <TableCell
                          sx={{
                            typography: "s2",
                            color: result ? "text.primary" : "text.tertiary",
                            fontWeight: result ? 600 : 400,
                          }}
                        >
                          {result ? "Result" : WHO[s.who]}
                        </TableCell>
                        <TableCell
                          sx={{
                            typography: "s2",
                            color: bad ? "status.danger.fg" : "text.secondary",
                            minWidth: 0,
                          }}
                        >
                          {s.who === "tool" ? (
                            <>
                              <Box component="span" sx={MONO}>
                                {s.text}
                              </Box>
                              <Box
                                component="div"
                                sx={{
                                  ...MONO,
                                  color: s.failing
                                    ? "status.danger.fg"
                                    : "text.tertiary",
                                }}
                              >
                                {`→ ${s.result}`}
                              </Box>
                            </>
                          ) : result ? (
                            <>
                              <Box component="span" sx={{ fontWeight: 600 }}>
                                {s.text}
                              </Box>
                              <Box
                                component="span"
                                sx={{ color: "text.tertiary" }}
                              >
                                {s.reward == null
                                  ? ` · ${rewardTextOf(s.reward)}`
                                  : ` · reward ${s.reward} · reward v1`}
                              </Box>
                              {s.failedCheck && (
                                <Box component="div" sx={{ typography: "s3" }}>
                                  {`Not met: ${s.failedCheck}`}
                                </Box>
                              )}
                            </>
                          ) : (
                            s.text
                          )}
                        </TableCell>
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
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
