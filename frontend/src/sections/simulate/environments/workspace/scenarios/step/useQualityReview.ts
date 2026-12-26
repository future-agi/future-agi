import { useMemo } from "react";
import {
  buildQualityReviewSummary,
  type QualityReviewCounts,
} from "src/api/simulate-environments/scenarioQualityReview";
import type { QualityReviewScenarioItem } from "../QualityReviewDrawer";
import type { ScenarioRow } from "./scenariosStep.types";

// This page's scenarios as the quality review reads them, and the whole suite's review summary.
export default function useQualityReview({
  rows,
  counts,
  totalScenarioCount,
  versioningEnabled,
}: {
  rows: ScenarioRow[];
  counts: QualityReviewCounts | null;
  totalScenarioCount: number;
  versioningEnabled: boolean;
}) {
  const qualityReviewItems = useMemo<QualityReviewScenarioItem[]>(
    () =>
      rows
        .filter((row) => Boolean(row.scenarioKey))
        .map((row) => ({
          scenarioKey: row.scenarioKey,
          name: row.name || row.title || row.scenarioKey,
          useCase: row.useCase ?? null,
          instruction: row.situation ?? null,
          tests: row.expected ?? null,
          qualityReview: row.qualityReview ?? null,
        })),
    [rows],
  );

  const qualityReviewSummary = useMemo(() => {
    if (!versioningEnabled) return null;
    return buildQualityReviewSummary({
      counts,
      items: qualityReviewItems,
      totalScenarioCount,
    });
  }, [versioningEnabled, counts, qualityReviewItems, totalScenarioCount]);

  return { qualityReviewItems, qualityReviewSummary };
}
