import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { SectionCard } from "../../components/primitives";
import {
  LOCK_NEEDS_BOTH,
  canLockSplit,
  checksStateOf,
  splitOf,
} from "../../_mock/release";
import { isBrowserRlEnv } from "../../_mock/release";
import { envLabelOf } from "../../_mock/envVersionKinds";
import { RlStepSheet } from "./RlBrowserParts";
import RlLockDialog from "./RlLockDialog";
import { KvRows, TextLink } from "./RlParts";
import { earlierLocksText, plural } from "./rlFormat";

/*
  RL access before the release is locked: how RL works here, then the three
  steps that get it ready — checks, split, lock.
*/
export default function RlBeforeLock({
  env,
  envState,
  patch,
  onGo,
  onReviewSplit,
}) {
  const st = checksStateOf(env, envState);
  const split = splitOf(envState);
  const shown = (label) => envLabelOf(env, envState, label);
  const version = shown(st.version);
  const running =
    envState?.releaseChecksRunning === st.version ||
    !!envState?.versionBuild?.first;
  /* Built from scratch and not saved yet: Save comes first, then Lock. */
  const unsaved = !!env?.builtFrom?.releaseStep && !env?.releaseSavedAt;
  const failedCount = Object.values(st.results).filter(
    (r) => r === "failed",
  ).length;
  const checksText = st.ready
    ? "5 of 5 passed"
    : failedCount
      ? `${failedCount} failed`
      : "Checks pending";
  const [confirm, setConfirm] = useState(false);
  const tasks = split.train.length + split.test.length;

  /* A lock needs both splits. */
  const bothSplits = canLockSplit(envState);
  const earlier = earlierLocksText(env, envState);
  const lockHint = unsaved
    ? "Save this release first, then lock it."
    : !st.ready && !running
      ? "All five checks must pass before this release can be locked."
      : !bothSplits
        ? LOCK_NEEDS_BOTH
        : "";

  const steps = [
    {
      n: 1,
      name: "Release checks",
      state: checksText,
      stateColor: st.ready
        ? "status.success.fg"
        : failedCount
          ? "status.danger.fg"
          : "text.tertiary",
      action: <TextLink onClick={() => onGo("overview")}>View</TextLink>,
    },
    {
      n: 2,
      name: "Split",
      state: tasks
        ? `Train ${split.train.length} · Test ${split.test.length}${split.moved ? ` · ${split.moved} moved by you` : ""}`
        : "No scenarios yet",
      action: (
        <TextLink onClick={onReviewSplit} disabled={!tasks}>
          Review split
        </TextLink>
      ),
    },
    {
      n: 3,
      name: `Lock ${version}`,
      state: "Not locked",
      action: patch ? (
        <Tooltip arrow title={lockHint}>
          <span>
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={!st.ready || running || unsaved || !bothSplits}
              onClick={() => setConfirm(true)}
              startIcon={
                <Iconify icon="solar:lock-keyhole-linear" width={14} />
              }
            >
              {`Lock ${version}`}
            </Button>
          </span>
        </Tooltip>
      ) : null,
    },
  ];

  return (
    <Stack spacing={2}>
      <SectionCard dense title="How RL works here">
        <KvRows
          rows={[
            { k: "Who trains", v: "Your trainer and model, on your side" },
            {
              k: "We run",
              v: "The task, the world, simulated people, grading, the replay",
            },
            {
              k: "Reward",
              v: (
                <>
                  1 = passed · 0 = failed ·{" "}
                  <Box component="span" sx={{ color: "text.tertiary" }}>
                    not graded = no reward
                  </Box>
                </>
              ),
              action: (
                <TextLink onClick={() => onGo("evals")}>See checks</TextLink>
              ),
            },
            {
              k: "Tasks",
              v: `${plural(tasks, "scenario")} · 1 task each`,
            },
          ]}
        />
      </SectionCard>

      {isBrowserRlEnv(env) && <RlStepSheet env={env} envState={envState} />}

      <SectionCard
        dense
        title="Get ready"
        subtitle="Locking fixes the split and the checks"
      >
        {steps.map((s, i) => (
          <Stack
            key={s.n}
            direction="row"
            alignItems="center"
            spacing={2}
            sx={{
              minHeight: 36,
              px: 1.5,
              py: 0.25,
              borderTop: i ? 1 : 0,
              borderColor: "divider",
            }}
          >
            <Typography
              sx={{
                typography: "s2",
                color: "text.tertiary",
                width: 16,
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {s.n}
            </Typography>
            <Typography sx={{ typography: "s2", fontWeight: 500, width: 140 }}>
              {s.name}
            </Typography>
            <Typography
              sx={{
                typography: "s2",
                flex: 1,
                minWidth: 0,
                color: s.stateColor || "text.secondary",
              }}
            >
              {s.state}
            </Typography>
            {s.action}
          </Stack>
        ))}
      </SectionCard>

      <Box sx={{ px: 0.5 }}>
        <Typography sx={{ typography: "s2", fontWeight: 600, mb: 0.25 }}>
          Connect
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {`Endpoint, key and command appear once ${version} is locked.`}
        </Typography>
        {earlier && (
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}
          >
            {earlier}
          </Typography>
        )}
      </Box>

      {confirm && (
        <RlLockDialog
          env={env}
          envState={envState}
          patch={patch}
          version={version}
          onClose={() => setConfirm(false)}
        />
      )}
    </Stack>
  );
}
RlBeforeLock.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  patch: PropTypes.func,
  onGo: PropTypes.func.isRequired,
  onReviewSplit: PropTypes.func.isRequired,
};
