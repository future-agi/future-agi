import PropTypes from "prop-types";
import { useState } from "react";
import { Box, MenuItem, Stack, TextField, Typography } from "@mui/material";
import { useSearchParams } from "react-router-dom";
import {
  RL_REFUSALS,
  RL_SCALE,
  TOOL_FORMATS,
  orsCodeOf,
  rlCodeOf,
} from "../_mock/release";
import {
  RlKeyRow,
  RlRefusal,
  RlRewardLine,
  RlSessions,
} from "../workspace/RlAccessParts";
import { rlOpenOf, splitsOf } from "../_mock/catalogue";
import { RlClientCode, RlScaleFacts } from "../workspace/RlScaleFacts";

/*
  RL access from the catalogue (rl.md step 1: Catalogue → environment → RL
  access). A launch world ships as a locked release with train and test
  splits, so a trainer can start from here without adopting it first. Test
  tasks are listed for evaluation without their answers.
*/
const Row = ({ label, children }) => (
  <Stack
    direction="row"
    spacing={2}
    sx={{
      px: 1.5,
      py: 0.875,
      borderTop: "1px solid",
      borderColor: "divider",
      "&:first-of-type": { borderTop: 0 },
    }}
  >
    <Typography
      sx={{
        typography: "s2",
        color: "text.tertiary",
        width: 150,
        flexShrink: 0,
      }}
    >
      {label}
    </Typography>
    <Box sx={{ typography: "s2", color: "text.primary", minWidth: 0 }}>
      {children}
    </Box>
  </Stack>
);
Row.propTypes = { label: PropTypes.node, children: PropTypes.node };

export default function WorldRlAccess({ world }) {
  const entry = world.entry;
  const n = world.scenarios || 40;
  const ready = rlOpenOf(entry, n);
  const host = entry?.host || null;
  const [split, setSplit] = useState("train");
  const [format, setFormat] = useState("openai");
  const reward = "v1";
  const [keys, setKeys] = useState([]);
  const [sessions, setSessions] = useState([]);
  const [params] = useSearchParams();
  const refusal = RL_REFUSALS[params.get("rl")] || null;

  if (!ready)
    return (
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {entry?.release?.testOnly
          ? "Test only · no training · RL access unavailable"
          : host
          ? `On ${host.name} only · RL access needs a tested adapter and train/test splits`
          : "RL access opens once this world passes its release checks and ships as a locked release with train and test splits."}
      </Typography>
    );

  /* Code names the world by its readable environment id (env-voice-support),
     not its catalogue number (V15). */
  const codeId = entry.templateId || entry.id;
  const sp = splitsOf(entry, n);
  const { train, test, validation } = sp;
  const code = rlCodeOf(
    { id: codeId, tools: world.template?.tools || [] },
    {
      lockedRelease: { version: entry.release.version, rewardVersion: reward },
      rlReward: reward,
    },
    split,
    format,
  );

  return (
    <Stack spacing={2}>
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        Train your own model on this world. We run the world, the simulated
        people and the reward; sessions use the same credits as simulations.
      </Typography>

      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
        }}
      >
        {host && (
          <Row label="Source">{`${host.name} · runs here through a tested adapter`}</Row>
        )}
        <Row label="Release">
          {`${entry.release.version} · locked · ${host ? "its own grader" : `reward ${reward}`}`}
        </Row>
        <Row label="Splits">
          {`Train ${train}${validation ? ` · Validation ${validation}` : ""} · Test ${test} tasks (test answers and hidden checks stay hidden)`}
        </Row>
        {host ? (
          <Row label="Reward">
            {entry.scoring}. A scoring failure is a grading error, never 0.
          </Row>
        ) : (
          <>
            <Row label="Reward">
              From the same sub-goal checks and judged criteria that decide a
              run&apos;s pass or fail. A scoring failure is a grading error,
              never 0.
            </Row>
          </>
        )}
      </Box>

      <Stack direction="row" spacing={1.5} useFlexGap sx={{ flexWrap: "wrap" }}>
        <TextField
          select
          size="small"
          label="Split"
          value={split}
          onChange={(e) => setSplit(e.target.value)}
          sx={{ width: 180 }}
        >
          <MenuItem value="train">{`Train · ${train} tasks`}</MenuItem>
          {validation && (
            <MenuItem value="validation">{`Validation · ${validation} tasks`}</MenuItem>
          )}
          <MenuItem value="test">{`Test · ${test} tasks`}</MenuItem>
        </TextField>
        <TextField
          select
          size="small"
          label="Tool format"
          value={format}
          onChange={(e) => setFormat(e.target.value)}
          sx={{ width: 180 }}
        >
          {TOOL_FORMATS.map((f) => (
            <MenuItem key={f.id} value={f.id}>
              {f.label}
            </MenuItem>
          ))}
        </TextField>
      </Stack>

      <RlRefusal refusal={refusal} />

      <RlRewardLine
        reward={reward}
        release={entry.release.version}
        host={host}
      />

      <RlKeyRow
        created={keys}
        onCreate={() => {
          const k = {
            id: `rlk-${Date.now().toString(36)}`,
            masked: `fi_rl_••••••••${Math.random().toString(36).slice(2, 6)}`,
          };
          setKeys((ks) => [k, ...ks]);
          return k;
        }}
      />

      <RlClientCode
        sdk={code}
        ors={orsCodeOf(codeId, entry.release.version, split)}
      />

      <RlScaleFacts
        credits={sessions.reduce((n, x) => n + (x.credits || 0), 0)}
      />

      <RlSessions
        sessions={sessions}
        releaseOf={(x) => x.release}
        tryDisabled={!!refusal}
        onTry={() =>
          setSessions((ss) => [
            {
              id: `rl-${Date.now().toString(36)}`,
              task: `Task ${ss.length + 1}`,
              split,
              status: "Complete",
              release: entry.release.version,
              rewardVersion: reward,
              reward: 1,
              credits: RL_SCALE.creditsPerSession,
            },
            ...ss,
          ])
        }
      />
    </Stack>
  );
}
WorldRlAccess.propTypes = { world: PropTypes.object.isRequired };
