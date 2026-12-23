import type { ComponentProps, ComponentType } from "react";

import { useHarnessRunReport } from "src/api/harness/releases";
import OfficialBenchmarkScoreCardJs from "../OfficialBenchmarkScoreCard";
import type { RunPageEnv } from "./runPage.types";

type Release = RunPageEnv["benchmarkRelease"];

// Its `release = null` default reads as the type `null` from here.
const OfficialBenchmarkScoreCard =
  OfficialBenchmarkScoreCardJs as unknown as ComponentType<
    Pick<
      ComponentProps<typeof OfficialBenchmarkScoreCardJs>,
      "officialScore" | "sx"
    > & { release?: Release }
  >;

export default function BenchmarkRunOfficialScore({
  envId,
  executionId,
  live,
  release,
}: {
  envId: string;
  executionId: string;
  live: boolean;
  release?: Release;
}) {
  const benchmarkReport = useHarnessRunReport(envId, executionId, null, {
    live,
  });
  const officialBenchmarkScore =
    benchmarkReport.data?.officialBenchmarkScore || null;
  if (!officialBenchmarkScore) return null;
  return (
    <OfficialBenchmarkScoreCard
      officialScore={officialBenchmarkScore}
      release={release}
      sx={{ mt: 1.5, mb: 1.5 }}
    />
  );
}
