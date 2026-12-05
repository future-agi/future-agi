import PropTypes from "prop-types";
import { useState } from "react";
import { Link as RouterLink, useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  MenuItem,
  Stack,
  Tab,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CodeBlock from "src/components/code-block";
import { SegmentedTabs } from "src/components/tabs/tabs";
import { paths } from "src/routes/paths";
import { SectionCard } from "../../components/primitives";
import {
  LOCK_NEEDS_BOTH,
  isBrowserRlEnv,
  RL_REFUSALS,
  TOOL_FORMATS,
  activeKeyOf,
  canLockSplit,
  checksStateOf,
  isToolFormat,
  rewardLabelOf,
  rlKeyPatch,
  revokeKeyPatch,
  runChecksPatch,
} from "../../_mock/release";
import { envLabelOf } from "../../_mock/envVersionKinds";
import {
  costEstimateOf,
  keyCheckOf,
  nextRunNameOf,
  rlCommandOf,
  rlEndpointOf,
  baselineOf,
  testResultsOf,
  testRunPatch,
} from "../../_mock/rlRuns";
import { rlOrsExampleOf } from "../../_mock/rlCode";
import { rlAgentNameOf, rlControlOf } from "../../_mock/rlBrowser";
import { driveFitOf, firstWayOf, rlWaysOf } from "../../_mock/rlWays";
import { RlScaleFacts } from "../RlScaleFacts";
import { RlRefusal } from "../RlAccessParts";
import RlGuideDrawer from "../RlGuideDrawer";
import { RlStepSheet } from "./RlBrowserParts";
import RlExamDialog from "./RlExamDialog";
import RlLockDialog from "./RlLockDialog";
import RlUnlockDialog from "./RlUnlockDialog";
import { CopyButton, Gate, KvRows, TextLink } from "./RlParts";
import RlRunsTable from "./RlRunsTable";
import RlTestTable from "./RlTestTable";
import { dateText, earlierLocksText, permReasonsOf, plural } from "./rlFormat";
import { useRoleGates } from "../../_mock/previewRole";

const OUTLINE = {
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};

/*
  RL access once the release is locked: a one-line header, Connect (ways in,
  endpoint, key, one command), the training runs that came back, the test
  split, then the full example.
  `lockControls` is off for a ready world, whose lock is not the viewer's to
  change; `onRunTest` is absent where there is no environment to run in.
*/
export default function RlAfterLock({
  env,
  envState,
  patch,
  runs,
  onOpenRun,
  onRunTest,
  onGo,
  lockControls = true,
}) {
  const perm = permReasonsOf(useRoleGates());
  const locked = envState.lockedRelease;
  const shown = (label) => envLabelOf(env, envState, label);
  const version = shown(locked.version);
  const [guide, setGuide] = useState(false);
  const ways = rlWaysOf(env, envState);
  const [picked, setPicked] = useState(null);
  /* A way that can't be used is never the one shown. */
  const drive = ways.find((w) => w.id === picked && w.enabled)
    ? picked
    : firstWayOf(ways);
  const way = ways.find((w) => w.id === drive);
  const [checked, setChecked] = useState(null);
  const [confirm, setConfirm] = useState(null);
  /* A model checkpoint is scored on test through its address. */
  const [exam, setExam] = useState(null);
  /* The long example stays folded: the one command above is enough to start. */
  const [fullOpen, setFullOpen] = useState(false);
  const key = activeKeyOf(envState);
  const endpoint = rlEndpointOf(env);
  const command = rlCommandOf(
    drive,
    env,
    nextRunNameOf(runs, way.way, rlAgentNameOf(env, envState)),
  );
  const fit = driveFitOf(env, envState);

  /* ?rl=capacity or ?rl=credits shows a refused session; ?rl_format=x is unknown. */
  const [params] = useSearchParams();
  const refusal = RL_REFUSALS[params.get("rl")] || null;
  const format = envState.rlToolFormat || params.get("rl_format") || "ors";
  const badFormat = !isToolFormat(format);
  const credits = runs.reduce((n, r) => n + r.credits, 0);
  const running = runs.filter((r) => r.status === "Running").length;
  /* What a run costs before it starts, and each run's test-split score. */
  const cost = costEstimateOf(envState);
  const tests = testResultsOf(env, envState, runs);

  /* Edits since the lock: the lock stays on its version until it is locked again. */
  const st = checksStateOf(env, envState);
  const edited = st.version !== locked.version;
  const bothSplits = canLockSplit(envState);
  const lockAgain = () => {
    if (st.ready) return setConfirm("lock");
    /* The checks are stale on the new version: run them first. */
    const next = { ...envState, ...runChecksPatch(env, envState) };
    patch?.(runChecksPatch(env, envState));
    if (checksStateOf(env, next).ready) setConfirm("lock");
    else onGo?.("overview");
    return null;
  };

  const earlier = earlierLocksText(env, envState);
  const header = [
    version,
    `locked ${dateText(locked.at)}`,
    `Train ${locked.splits.train.length}`,
    `Test ${locked.splits.test.length}`,
    `Reward ${rewardLabelOf(locked.rewardVersion)} (pass/fail)`,
  ].join(" · ");
  const reasons = ways.filter((w) => !w.enabled).map((w) => w.reason);

  return (
    <Stack spacing={2}>
      <Box>
        <Stack direction="row" alignItems="center" spacing={1.5}>
          <Typography
            noWrap
            sx={{ typography: "s2", color: "text.secondary", flex: 1 }}
          >
            {header}
          </Typography>
          {patch && lockControls && (
            <Button
              size="small"
              variant="outlined"
              onClick={() => setConfirm("unlock")}
              sx={OUTLINE}
            >
              Unlock
            </Button>
          )}
          <Button
            size="small"
            variant="outlined"
            onClick={() => setGuide(true)}
            startIcon={<Iconify icon="solar:book-2-linear" width={16} />}
            sx={OUTLINE}
          >
            Read the guide
          </Button>
        </Stack>
        {earlier && (
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}
          >
            {earlier}
          </Typography>
        )}
      </Box>

      {edited && lockControls && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{
            border: 1,
            borderColor: "divider",
            borderRadius: 1,
            px: 1.5,
            py: 0.75,
          }}
        >
          <Iconify
            icon="solar:info-circle-linear"
            width={14}
            sx={{ color: "status.warning.fg", flexShrink: 0 }}
          />
          <Typography sx={{ typography: "s2", flex: 1, minWidth: 0 }}>
            {`${shown(st.version)} has edits since ${version} was locked. Training stays on ${version}.`}
          </Typography>
          {patch && (
            <Tooltip arrow title={bothSplits ? "" : LOCK_NEEDS_BOTH}>
              <span>
                <Button
                  size="small"
                  variant="outlined"
                  disabled={!bothSplits}
                  onClick={lockAgain}
                  startIcon={
                    <Iconify icon="solar:lock-keyhole-linear" width={14} />
                  }
                  sx={OUTLINE}
                >
                  {`Lock ${shown(st.version)}`}
                </Button>
              </span>
            </Tooltip>
          )}
        </Stack>
      )}

      <SectionCard
        dense
        title="Connect"
        action={
          <SegmentedTabs value={drive} onChange={(_, v) => setPicked(v)}>
            {ways.map((w) => (
              <Tab
                key={w.id}
                value={w.id}
                label={w.short || w.label}
                title={w.label}
                disabled={!w.enabled}
              />
            ))}
          </SegmentedTabs>
        }
      >
        {reasons.length > 0 && (
          <Typography
            sx={{
              typography: "s3",
              color: "text.tertiary",
              px: 1.5,
              py: 0.75,
              borderBottom: 1,
              borderColor: "divider",
            }}
          >
            {reasons.join(" · ")}
          </Typography>
        )}
        <KvRows
          rows={[
            {
              k: "Endpoint",
              v: (
                <Typography
                  noWrap
                  sx={{ typography: "s2", fontFamily: "monospace" }}
                >
                  {endpoint}
                </Typography>
              ),
              action: <CopyButton value={endpoint} label="Copy endpoint" />,
            },
            {
              k: "Key",
              v: (
                <Box>
                  <Typography sx={{ typography: "s2" }}>
                    RL trainer key
                    <Box component="span" sx={{ color: "text.tertiary" }}>
                      {" · works on every RL environment in this workspace"}
                    </Box>
                  </Typography>
                  <Typography
                    sx={{
                      typography: "s3",
                      color: "text.secondary",
                      fontFamily: "monospace",
                    }}
                  >
                    {key ? key.masked : "No key yet"}
                    {key?.revokedAt && (
                      <Box
                        component="span"
                        sx={{
                          ml: 1,
                          fontFamily: "inherit",
                          color: "status.danger.fg",
                        }}
                      >
                        Revoked
                      </Box>
                    )}
                    {key && (
                      <Box
                        component={RouterLink}
                        to={paths.dashboard.settings.developer}
                        sx={{
                          ml: 1.5,
                          fontFamily: "inherit",
                          color: "text.tertiary",
                          textDecoration: "underline",
                        }}
                      >
                        All keys
                      </Box>
                    )}
                    {key && !key.revokedAt && patch && (
                      <Gate reason={perm.revoke}>
                        <TextLink
                          disabled={!!perm.revoke}
                          onClick={() => {
                            patch(revokeKeyPatch(envState, key.id));
                            setChecked(null);
                          }}
                          sx={{
                            ml: 1.5,
                            typography: "s3",
                            fontWeight: 400,
                            fontFamily: "inherit",
                            color: perm.revoke
                              ? "text.disabled"
                              : "text.tertiary",
                          }}
                        >
                          Revoke
                        </TextLink>
                      </Gate>
                    )}
                  </Typography>
                  {checked && (
                    <Stack
                      direction="row"
                      alignItems="center"
                      spacing={0.5}
                      sx={{ mt: 0.25 }}
                    >
                      <Iconify
                        icon={
                          checked.ok
                            ? "solar:check-circle-linear"
                            : "solar:danger-circle-linear"
                        }
                        width={14}
                        sx={{
                          color: checked.ok
                            ? "status.success.fg"
                            : "status.danger.fg",
                        }}
                      />
                      <Typography
                        sx={{
                          typography: "s3",
                          color: checked.ok
                            ? "status.success.fg"
                            : "status.danger.fg",
                        }}
                      >
                        {checked.ok
                          ? `Works · ${checked.split} split · ${plural(checked.tasks, "task")}`
                          : "Revoked · create a new key"}
                      </Typography>
                    </Stack>
                  )}
                </Box>
              ),
              action: (
                <Stack direction="row" spacing={1}>
                  {patch && (
                    <Gate reason={perm.key}>
                      <Button
                        size="small"
                        variant="outlined"
                        disabled={!!perm.key}
                        onClick={() => {
                          patch(rlKeyPatch(envState, "train"));
                          setChecked(null);
                        }}
                        sx={OUTLINE}
                      >
                        Create key
                      </Button>
                    </Gate>
                  )}
                  <Button
                    size="small"
                    variant="outlined"
                    disabled={!key}
                    onClick={() => setChecked(keyCheckOf(envState))}
                    sx={OUTLINE}
                  >
                    Check key
                  </Button>
                </Stack>
              ),
            },
            {
              k: "Cost",
              v: (
                <>
                  {`≈ ${cost.credits.toLocaleString()} credits per run`}
                  <Box component="span" sx={{ color: "text.tertiary" }}>
                    {` · ${cost.tasks} tasks × ${cost.perTask} attempts × ${cost.each} · cancelled attempts are free`}
                  </Box>
                </>
              ),
            },
            ...(drive === "whole_agent" && fit.refused > 0
              ? [
                  {
                    k: "Tasks",
                    v: (
                      <>
                        {`${fit.runnable} of ${fit.total} tasks run this way`}
                        <Box component="span" sx={{ color: "text.tertiary" }}>
                          {" · the rest have simulated actors"}
                        </Box>
                      </>
                    ),
                  },
                ]
              : []),
            {
              k: "Split",
              v: (
                <>
                  Train
                  <Box component="span" sx={{ color: "text.tertiary" }}>
                    {" · test is measured with a normal run"}
                  </Box>
                </>
              ),
              action: onRunTest ? (
                <Button
                  size="small"
                  variant="outlined"
                  onClick={onRunTest}
                  sx={OUTLINE}
                >
                  Run test split
                </Button>
              ) : null,
            },
          ]}
        />
        <Box sx={{ p: 1.5, borderTop: 1, borderColor: "divider" }}>
          <CodeBlock code={command} />
        </Box>
      </SectionCard>

      {isBrowserRlEnv(env) && <RlStepSheet env={env} envState={envState} />}

      <Box>
        <Typography sx={{ typography: "s1", fontWeight: 600, mb: 1 }}>
          Training runs
        </Typography>
        {runs.length ? (
          <RlRunsTable runs={runs} onOpen={onOpenRun} />
        ) : (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {key
              ? "No runs yet. They show here once a trainer connects."
              : "No runs yet. Create a key, then run the command."}
          </Typography>
        )}
      </Box>

      {runs.length > 0 && (
        <RlTestTable
          rows={tests}
          baseline={baselineOf(envState)}
          onOpenRun={(run) => onOpenRun(run.id)}
          onScore={
            patch
              ? (run) =>
                  run.way === "model"
                    ? setExam(run)
                    : patch(testRunPatch(env, envState, run))
              : null
          }
        />
      )}

      <SectionCard
        dense
        title="Full example"
        action={
          <Stack direction="row" spacing={1} alignItems="center">
            {fullOpen && (
              <TextField
                select
                size="small"
                value={format}
                error={badFormat}
                onChange={(e) => patch?.({ rlToolFormat: e.target.value })}
                inputProps={{ "aria-label": "Tool format" }}
                SelectProps={{
                  renderValue: (v) =>
                    TOOL_FORMATS.find((f) => f.id === v)?.label || v,
                }}
                sx={{ minWidth: 160 }}
              >
                {badFormat && (
                  <MenuItem value={format} disabled>
                    {format}
                  </MenuItem>
                )}
                {TOOL_FORMATS.map((f) => (
                  <MenuItem key={f.id} value={f.id}>
                    {f.label}
                  </MenuItem>
                ))}
              </TextField>
            )}
            <Button
              size="small"
              variant="outlined"
              onClick={() => setFullOpen((v) => !v)}
              sx={{ color: "text.primary", borderColor: "divider" }}
            >
              {fullOpen ? "Hide" : "Show"}
            </Button>
          </Stack>
        }
      >
        {(fullOpen || refusal || badFormat) && (
          <Stack spacing={1.5} sx={{ p: 1.5 }}>
            {badFormat && (
              <Typography sx={{ typography: "s3", color: "status.danger.fg" }}>
                {`Unknown format "${format}". Use ORS, OpenAI tools, Anthropic tools or MCP.`}
              </Typography>
            )}
            <RlRefusal refusal={refusal} />
            <CodeBlock
              code={rlOrsExampleOf(
                env,
                badFormat ? "ors" : format,
                rlControlOf(env, envState),
              )}
            />
            <RlScaleFacts running={running} credits={credits} />
          </Stack>
        )}
      </SectionCard>

      <RlGuideDrawer
        open={guide}
        onClose={() => setGuide(false)}
        env={env}
        envState={envState}
      />

      {exam && (
        <RlExamDialog
          run={exam}
          onClose={() => setExam(null)}
          onScore={(address) =>
            patch?.(testRunPatch(env, envState, exam, Date.now(), { address }))
          }
        />
      )}
      {confirm === "lock" && (
        <RlLockDialog
          env={env}
          envState={envState}
          patch={patch}
          version={shown(st.version)}
          onClose={() => setConfirm(null)}
        />
      )}
      {confirm === "unlock" && (
        <RlUnlockDialog
          envState={envState}
          patch={patch}
          version={version}
          onClose={() => setConfirm(null)}
        />
      )}
    </Stack>
  );
}
RlAfterLock.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  patch: PropTypes.func,
  runs: PropTypes.array.isRequired,
  onOpenRun: PropTypes.func.isRequired,
  onRunTest: PropTypes.func,
  onGo: PropTypes.func,
  lockControls: PropTypes.bool,
};
