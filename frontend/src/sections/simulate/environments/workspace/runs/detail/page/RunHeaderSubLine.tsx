import { Box, Skeleton, Tooltip, Typography } from "@mui/material";

import { fToNow } from "src/utils/format-time";
import { isUnconnectedBenchmarkEnv } from "../../../../benchmarks/benchmarkCopy";
import { lockedVersionSplitInline } from "../../../workspace.constants";
import { formatAgentVersionLabel } from "../../agentVersionLabel";
import type { RunIdentity, RunPageEnv, RunStats } from "./runPage.types";

interface RunHeaderSubLineProps {
  env: RunPageEnv;
  identity: RunIdentity | null;
  stats: RunStats;
  runPending: boolean;
}

/** Which agent, environment and scenarios the run used, and when it started. */
export default function RunHeaderSubLine({
  env,
  identity,
  stats,
  runPending,
}: RunHeaderSubLineProps) {
  const isBenchmark = Boolean(env?.benchmarkRelease?.isLocked);
  // finishedAt is a known gap (the executions row carries no end time), so the
  // sub-line reports when the run STARTED rather than inventing a finish.
  const startedLabel = identity?.startedAt ? fToNow(identity.startedAt) : "";
  // The agent version this run was pinned to (including branch @ sha for GitHub
  // agents), else the one it was recorded with, else the environment's test subject name.
  const subjectName =
    typeof env?.testSubject === "string"
      ? env.testSubject
      : env?.testSubject?.name || null;
  const versionLabel = formatAgentVersionLabel(
    identity?.pinnedAgentVersion,
    identity?.agentVersion,
  );
  const agentLabel = versionLabel || subjectName || "-";
  const connectedAgentName =
    isBenchmark && !isUnconnectedBenchmarkEnv(env)
      ? (typeof subjectName === "string" && subjectName.trim()) ||
        env?.composition?.agent?.name?.trim() ||
        null
      : null;
  const agentSubLine = connectedAgentName
    ? versionLabel && versionLabel !== "-"
      ? `${connectedAgentName} · ${versionLabel}`
      : connectedAgentName
    : `agent ${agentLabel}`;
  const envLabel = identity?.environmentVersion?.label
    ? `env ${identity.environmentVersion.label}`
    : null;
  const suiteLabel = identity?.suiteVersion?.label
    ? `${isBenchmark ? "tasks" : "scenarios"} ${identity.suiteVersion.label}`
    : null;
  // The sub-line keeps agent, env, scenarios and when; the rest of what the
  // run was pinned to is in its hover card.
  const runDetails = [
    env.name,
    `${stats.total} tasks`,
    suiteLabel,
    lockedVersionSplitInline(identity?.lockedVersion, identity?.split),
    identity?.seed != null && `seed ${identity.seed}`,
    startedLabel && `started ${startedLabel}`,
  ]
    .filter(Boolean)
    .join(" · ");
  const resumeState = identity?.resume;
  const lastResume = resumeState?.history?.at(-1);

  if (runPending) {
    return (
      <Box sx={{ height: 16, display: "flex", alignItems: "center" }}>
        <Skeleton variant="rounded" width={200} height={10} />
      </Box>
    );
  }
  return (
    <Tooltip arrow describeChild placement="bottom-start" title={runDetails}>
      <Typography
        noWrap
        sx={{
          typography: "s3",
          color: "text.subtitle",
          width: "fit-content",
          maxWidth: "100%",
          borderRadius: 0.5,
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "border.focus",
            outlineOffset: 2,
          },
        }}
        tabIndex={0}
      >
        {/* No summary yet: name the environment, not 'agent -'. */}
        {identity ? agentSubLine : env.name}
        {envLabel ? ` · ${envLabel}` : ""}
        {suiteLabel ? ` · ${suiteLabel}` : ""}
        {/* Before the time, so a narrow header cuts the time, not this. */}
        {resumeState?.resumable
          ? ` · ${resumeState.unfinished} not finished`
          : ""}
        {startedLabel ? ` · ${startedLabel}` : ""}
        {lastResume ? ` · resumed ${fToNow(lastResume.at)}` : ""}
      </Typography>
    </Tooltip>
  );
}
