import { useHarnessRunReport } from "src/api/harness/releases";
import OfficialBenchmarkScoreCard from "../OfficialBenchmarkScoreCard";
import type { RunPageEnv } from "./runPage.types";

type Release = RunPageEnv["benchmarkRelease"];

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
