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
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CodeBlock from "src/components/code-block";
import { SegmentedTabs } from "src/components/tabs/tabs";
import { paths } from "src/routes/paths";
import { SectionCard } from "../../components/primitives";
import {
  RL_REFUSALS,
  TOOL_FORMATS,
  isToolFormat,
  orsCodeOf,
  rewardLabelOf,
  rlCodeOf,
  rlKeyPatch,
} from "../../_mock/release";
import { envLabelOf } from "../../_mock/envVersionKinds";
import {
  RL_DRIVES,
  costEstimateOf,
  keyCheckOf,
  rlCommandOf,
  rlEndpointOf,
  testResultsOf,
} from "../../_mock/rlRuns";
import { RlClientCode, RlScaleFacts } from "../RlScaleFacts";
import { RlRefusal } from "../RlAccessParts";
import RlGuideDrawer from "../RlGuideDrawer";
import { CopyButton, KvRows } from "./RlParts";
import RlRunsTable from "./RlRunsTable";
import RlTestTable from "./RlTestTable";
import { dateText, plural } from "./rlFormat";

const OUTLINE = {
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};

/*
  RL access once the release is locked: a one-line header, Connect (endpoint,
  key, one command), the full example, then the training runs that came back.
*/
export default function RlAfterLock({
  env,
  envState,
  patch,
  runs,
  onOpenRun,
  onRunTest,
}) {
  const locked = envState.lockedRelease;
  const version = envLabelOf(env, envState, locked.version);
  const [guide, setGuide] = useState(false);
  const [drive, setDrive] = useState(RL_DRIVES[0].id);
  const [checked, setChecked] = useState(null);
  /* The long SDK / ORS example stays folded: the one command above is enough to start. */
  const [fullOpen, setFullOpen] = useState(false);
  const keys = envState.rlKeys || [];
  const key = keys[0] || null;
  const endpoint = rlEndpointOf(env);
  const command = rlCommandOf(drive, env, runs.at(-1)?.name || "my-first-run");

  /* ?rl=capacity or ?rl=credits shows a refused session; ?rl_format=x is unknown. */
  const [params] = useSearchParams();
  const refusal = RL_REFUSALS[params.get("rl")] || null;
  const format = envState.rlToolFormat || params.get("rl_format") || "openai";
  const badFormat = !isToolFormat(format);
  const split = "train";
  const credits = (envState.rlSessions || []).reduce(
    (n, s) => n + (s.credits || 0),
    0,
  );
  const running = runs.filter((r) => r.status === "Running").length;
  /* What a run costs before it starts, and each version's test-split score. */
  const cost = costEstimateOf(envState);
  const tests = testResultsOf(env, envState, runs);

  const header = [
    version,
    `locked ${dateText(locked.at)}`,
    `Train ${locked.splits.train.length}`,
    `Test ${locked.splits.test.length}`,
    `Reward ${rewardLabelOf(locked.rewardVersion)} (pass/fail)`,
  ].join(" · ");

  return (
    <Stack spacing={2}>
      <Stack direction="row" alignItems="center" spacing={1.5}>
        <Typography
          noWrap
          sx={{ typography: "s2", color: "text.secondary", flex: 1 }}
        >
          {header}
        </Typography>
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

      <SectionCard
        dense
        title="Connect"
        action={
          <SegmentedTabs value={drive} onChange={(_, v) => setDrive(v)}>
            {RL_DRIVES.map((d) => (
              <Tab key={d.id} value={d.id} label={d.label} />
            ))}
          </SegmentedTabs>
        }
      >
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
                      {" · works only on RL routes"}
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
                  </Typography>
                  {checked && (
                    <Stack
                      direction="row"
                      alignItems="center"
                      spacing={0.5}
                      sx={{ mt: 0.25 }}
                    >
                      <Iconify
                        icon="solar:check-circle-linear"
                        width={14}
                        sx={{ color: "status.success.fg" }}
                      />
                      <Typography
                        sx={{ typography: "s3", color: "status.success.fg" }}
                      >
                        {`Works · ${checked.split} split · ${plural(checked.tasks, "task")}`}
                      </Typography>
                    </Stack>
                  )}
                </Box>
              ),
              action: (
                <Stack direction="row" spacing={1}>
                  {patch && (
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={() => {
                        patch(rlKeyPatch(envState, split));
                        setChecked(null);
                      }}
                      sx={OUTLINE}
                    >
                      Create key
                    </Button>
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
                    {` · ${cost.tasks} tasks × ${cost.perTask} attempts × ${cost.each}`}
                  </Box>
                </>
              ),
            },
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
              action: (
                <Button
                  size="small"
                  variant="outlined"
                  onClick={onRunTest}
                  sx={OUTLINE}
                >
                  Run test split
                </Button>
              ),
            },
          ]}
        />
        <Box sx={{ p: 1.5, borderTop: 1, borderColor: "divider" }}>
          <CodeBlock code={command} />
        </Box>
      </SectionCard>

      <Box>
        <Typography sx={{ typography: "s1", fontWeight: 600, mb: 1 }}>
          Training runs
        </Typography>
        {runs.length ? (
          <RlRunsTable runs={runs} onOpen={onOpenRun} />
        ) : (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            No runs yet. They show here once a trainer connects.
          </Typography>
        )}
      </Box>

      {runs.length > 0 && <RlTestTable rows={tests} onRunTest={onRunTest} />}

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
                {`Unknown format "${format}". Use OpenAI tools, Anthropic tools or MCP.`}
              </Typography>
            )}
            <RlRefusal refusal={refusal} />
            <RlClientCode
              sdk={rlCodeOf(
                env,
                envState,
                split,
                badFormat ? "openai" : format,
              )}
              ors={orsCodeOf(env.id, locked.version, split)}
            />
            <RlScaleFacts running={running} credits={credits || null} />
          </Stack>
        )}
      </SectionCard>

      <RlGuideDrawer
        open={guide}
        onClose={() => setGuide(false)}
        env={env}
        envState={envState}
      />
    </Stack>
  );
}
RlAfterLock.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  patch: PropTypes.func,
  runs: PropTypes.array.isRequired,
  onOpenRun: PropTypes.func.isRequired,
  onRunTest: PropTypes.func.isRequired,
};
