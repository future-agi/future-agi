import { Stack, Typography } from "@mui/material";
import {
  formatRepeatsMetric,
  graderLabelOf,
} from "../../../benchmarks/benchmarkCopy";
import { T12 } from "../../drawerStyles";
import { caseCountOf, isLockedBenchmark } from "./readyWorldText";
import type { AgentVersion, ReadyWorld, WorldSuite } from "./readyWorld.types";

interface LineProps {
  label: string;
  value?: string | null;
}

function Line({ label, value }: LineProps) {
  return (
    <Stack direction="row" spacing={2}>
      <Typography
        sx={{ ...T12, color: "text.secondary", width: 96, flexShrink: 0 }}
      >
        {label}
      </Typography>
      <Typography sx={{ ...T12, fontWeight: 600, color: "text.primary" }}>
        {value}
      </Typography>
    </Stack>
  );
}

function BenchmarkLines({ world }: { world: ReadyWorld }) {
  const benchmark = world.benchmarkRelease;
  if (!benchmark || !isLockedBenchmark(world)) return null;
  const grader = benchmark.graderLabel || graderLabelOf(benchmark.graderKind);
  return (
    <>
      {benchmark.repeats != null && (
        <Line
          label="Repeats"
          value={`${formatRepeatsMetric(
            benchmark.repeats,
            benchmark.metricName,
          )} · locked by benchmark release`}
        />
      )}
      {grader && <Line label="Grader" value={grader} />}
    </>
  );
}

interface AdoptReviewProps {
  world: ReadyWorld;
  suite: WorldSuite;
  version: AgentVersion | null;
}

/** What starting copies, and who will see it. */
export default function AdoptReview({
  world,
  suite,
  version,
}: AdoptReviewProps) {
  return (
    <Stack
      spacing={0.75}
      sx={{ pt: 1.5, borderTop: "1px solid", borderColor: "divider" }}
    >
      <Typography sx={{ ...T12, color: "text.tertiary" }}>
        Review before you adopt
      </Typography>
      {version && (
        <Line
          label="Agent version"
          value={version.version_name_display || version.version_name}
        />
      )}
      <Line
        label="Copied"
        value={[
          world.recordCount != null &&
            `${world.recordCount.toLocaleString()} seeded rows`,
          caseCountOf(world, suite),
          `release ${world.releaseName}`,
          world.versionNumber != null && `version ${world.versionNumber}`,
        ]
          .filter(Boolean)
          .join(" · ")}
      />
      <BenchmarkLines world={world} />
      <Line
        label="Visibility"
        value="Private to this workspace. The release stays unchanged."
      />
    </Stack>
  );
}
