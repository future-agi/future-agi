import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import LocalSteps from "../../environments/LocalSteps";
import {
  RL_SCALE,
  activeKeyOf,
  canLockSplit,
  checksStateOf,
  rewardLabelOf,
  rlKeyPatch,
} from "../../_mock/release";
import { envLabelOf } from "../../_mock/envVersionKinds";
import { benchGraderOf } from "../../_mock/rlBenchmark";
import { rlEndpointOf, rlCommandOf, nextRunNameOf } from "../../_mock/rlRuns";
import { rlAgentNameOf } from "../../_mock/rlBrowser";
import { useRoleGates } from "../../_mock/previewRole";
import RlLockDialog from "./RlLockDialog";
import RlUnlockDialog from "./RlUnlockDialog";
import { RlNewKeyDialog } from "./RlKeyDialogs";
import { Gate, TextLink } from "./RlParts";
import { dateText, permReasonsOf } from "./rlFormat";
import useRlRuns from "./useRlRuns";

const OUTLINE = {
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};
const mono = { fontFamily: "ui-monospace, Menlo, monospace" };

/*
  How to train on this environment, as plain instructions (user, 8 Dec: "clean
  like Run from code"): the release it trains on, then numbered steps with the
  command to copy, then the few facts a trainer needs. Runs land in
  Runs › Training runs.
*/
export default function RlTrainingGuide({ env, envState, patch, onGo }) {
  const perm = permReasonsOf(useRoleGates());
  const runs = useRlRuns(env, envState);
  const [dialog, setDialog] = useState(null);
  const [revealed, setRevealed] = useState(null);
  const shown = (label) => envLabelOf(env, envState, label);
  const locked = envState?.lockedRelease || null;
  const st = checksStateOf(env, envState);
  const unsaved = !!env?.builtFrom?.releaseStep && !env?.releaseSavedAt;
  const canLock = !!patch && st.ready && !unsaved && canLockSplit(envState);
  const key = activeKeyOf(envState);
  const keyLive = !!key && !key.revokedAt;
  const bench = benchGraderOf(env);
  const slugRun = nextRunNameOf(runs, "agent", rlAgentNameOf(env, envState));
  const trainCmd = rlCommandOf("agent", env, slugRun).split("\n").at(-1);
  const keyCmd =
    revealed && keyLive && revealed.id === key.id
      ? `export FI_API_KEY=${revealed.api} FI_SECRET_KEY=${revealed.secret}`
      : "export FI_API_KEY=… FI_SECRET_KEY=…";

  const createKey = () => {
    const rand = (n) =>
      Array.from({ length: n }, () =>
        "abcdefghijklmnopqrstuvwxyz0123456789".charAt(
          Math.floor(Math.random() * 36),
        ),
      ).join("");
    const api = `fi_rl_${rand(24)}`;
    const secret = `fi_sk_${rand(32)}`;
    const p = rlKeyPatch(envState, "train", api.slice(-4));
    patch(p);
    setRevealed({ id: p.rlKeys[0].id, api, secret });
    setDialog("key");
  };

  const keyReason = !locked ? "Lock a release first" : perm.key || "";

  const steps = [
    {
      title: "Install the kit",
      body: "Once per machine where your trainer runs.",
      cmd: "pip install agent-learning-kit",
    },
    {
      title: "Add your trainer key",
      body: "One key works on every RL environment in this workspace. The secret shows once.",
      extra: patch ? (
        <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 1 }}>
          <Typography
            sx={{
              typography: "s3",
              color: keyLive ? "text.secondary" : "text.tertiary",
              ...mono,
            }}
          >
            {keyLive ? key.masked : key ? "Key revoked" : "No key yet"}
          </Typography>
          <Tooltip arrow title={keyReason}>
            <span>
              <Button
                size="small"
                variant="outlined"
                disabled={!!keyReason}
                onClick={createKey}
                sx={OUTLINE}
              >
                {keyLive ? "New key" : "Create key"}
              </Button>
            </span>
          </Tooltip>
        </Stack>
      ) : null,
      cmd: keyCmd,
    },
    {
      title: "Run your trainer on this environment",
      body: "Each attempt gets one task from the train split and is graded when it ends.",
      cmd: trainCmd,
    },
    {
      title: "Name runs and rounds",
      body: "Send both with every attempt, so each run gets its own row and curve.",
      cmd: 'run="<name>", step=<round>',
    },
  ];

  return (
    <Stack spacing={2.5}>
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {bench
          ? `Your trainer calls this environment and ${bench.name}'s own grader grades every attempt.`
          : "Your trainer calls this environment and we grade every attempt: 1 if the scenario passes, 0 if it fails."}
      </Typography>

      {/* The release it trains on — the one thing to have first. */}
      <Stack
        direction="row"
        spacing={1.25}
        alignItems="flex-start"
        sx={{ p: 1.5, border: 1, borderColor: "divider", borderRadius: 1 }}
      >
        <Iconify
          icon="solar:lock-keyhole-linear"
          width={16}
          sx={{ color: "text.secondary", mt: 0.25, flexShrink: 0 }}
        />
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography
            sx={{ fontSize: 13, lineHeight: "20px", fontWeight: 500 }}
          >
            {locked
              ? `Trains on ${shown(locked.version)}, locked ${dateText(locked.at)}`
              : "Lock a release first"}
          </Typography>
          <Typography
            sx={{ fontSize: 12, lineHeight: "18px", color: "text.tertiary" }}
          >
            {locked
              ? `Train ${locked.splits.train.length} · Test ${locked.splits.test.length} · Reward ${rewardLabelOf(locked.rewardVersion)}. Test tasks never reach your trainer.`
              : "Locking fixes the tasks, the train/test split and the scorer, so rewards stay comparable."}
          </Typography>
        </Box>
        {locked
          ? patch && (
              <Gate reason={perm.unlock}>
                <TextLink
                  disabled={!!perm.unlock}
                  onClick={() => setDialog("unlock")}
                >
                  Unlock
                </TextLink>
              </Gate>
            )
          : patch &&
            (canLock ? (
              <Tooltip arrow title={perm.lock}>
                <span>
                  <Button
                    size="small"
                    variant="contained"
                    color="primary"
                    disabled={!!perm.lock}
                    onClick={() => setDialog("lock")}
                  >
                    {`Lock ${shown(st.version)}`}
                  </Button>
                </span>
              </Tooltip>
            ) : (
              <TextLink onClick={() => onGo("overview")}>View checks</TextLink>
            ))}
      </Stack>

      <LocalSteps steps={steps} />

      {/* What a trainer may need to know. */}
      <Box
        sx={{
          border: 1,
          borderColor: "divider",
          borderRadius: 1,
          "& > * + *": { borderTop: 1, borderColor: "divider" },
        }}
      >
        {[
          ["Endpoint", rlEndpointOf(env), true],
          [
            "Tool format",
            "ORS by default · OpenAI tools, Anthropic tools or MCP with ?format=",
          ],
          [
            "Limits",
            `${RL_SCALE.limit} sessions at once · ${RL_SCALE.maxHours} h per session · ${RL_SCALE.creditsPerSession} credits per session`,
          ],
        ].map(([k, v, isCode]) => (
          <Stack
            key={k}
            direction="row"
            spacing={1.5}
            sx={{ px: 1.5, py: 0.75 }}
          >
            <Typography
              sx={{
                fontSize: 12,
                lineHeight: "18px",
                color: "text.tertiary",
                width: 96,
                flexShrink: 0,
              }}
            >
              {k}
            </Typography>
            <Typography
              sx={{
                fontSize: 12,
                lineHeight: "18px",
                color: "text.secondary",
                minWidth: 0,
                wordBreak: "break-all",
                ...(isCode && mono),
              }}
            >
              {v}
            </Typography>
          </Stack>
        ))}
      </Box>

      {dialog === "lock" && (
        <RlLockDialog
          env={env}
          envState={envState}
          patch={patch}
          version={shown(st.version)}
          onClose={() => setDialog(null)}
        />
      )}
      {dialog === "unlock" && locked && (
        <RlUnlockDialog
          envState={envState}
          patch={patch}
          version={shown(locked.version)}
          onClose={() => setDialog(null)}
        />
      )}
      {dialog === "key" && revealed && (
        <RlNewKeyDialog
          apiKey={revealed.api}
          secretKey={revealed.secret}
          onClose={() => setDialog(null)}
        />
      )}
    </Stack>
  );
}
RlTrainingGuide.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  /* Null for a read-only viewer: no lock, unlock or key. */
  patch: PropTypes.func,
  onGo: PropTypes.func.isRequired,
};
