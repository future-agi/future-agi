import { Typography } from "@mui/material";
import { countsLine } from "../lifecycleView";
import MustPassProtectionBar from "../MustPassProtectionBar";
import type { ScenarioAccess } from "./scenarioAccess";
import type { ScenarioFilterState } from "./useScenarioFilters";
import type { ScenarioPage } from "./scenariosStep.types";

interface ScenarioProofBarProps {
  envId: string;
  access: ScenarioAccess;
  filter: ScenarioFilterState;
  pageData: ScenarioPage;
  suiteTotal: number;
  archivedCount: number;
  onFilterNotProved?: () => void;
}

// The line under the suites: must-pass protection, proof counts and the validate controls.
export default function ScenarioProofBar({
  envId,
  access: { isBenchmark, versioningEnabled, rowsLocked },
  filter,
  pageData,
  suiteTotal,
  archivedCount,
  onFilterNotProved,
}: ScenarioProofBarProps) {
  const { proofCounts } = pageData;
  const mustPassCount =
    typeof proofCounts?.must_pass === "number"
      ? proofCounts.must_pass
      : pageData.rows.filter((row) => row.lifecycle?.must_pass === true).length;
  // Only versioned environments carry lifecycle counts; unversioned ones show no line and no State filter.
  const countsText = isBenchmark
    ? "Graded by the benchmark"
    : countsLine(proofCounts);
  // Every scenario not archived, which is what Re-prove all proves again.
  const reproveCount = proofCounts
    ? (proofCounts.proved ?? 0) +
      (proofCounts.kept_as_written ?? 0) +
      (proofCounts.not_proved ?? 0)
    : 0;

  return (
    <>
      <MustPassProtectionBar
        envId={envId}
        suiteTotal={suiteTotal}
        mustPassSummary={
          pageData.mustPassSummary ??
          (mustPassCount > 0
            ? { total: mustPassCount, not_protected: 0, failing_now: 0 }
            : null)
        }
        countsText={countsText}
        archivedCount={archivedCount}
        showingArchived={filter.showingArchived}
        onToggleArchived={filter.toggleArchived}
        mustPassFilterActive={filter.mustPassFilterActive}
        onToggleMustPassFilter={filter.handleToggleMustPassFilter}
        onFilterNotProved={onFilterNotProved}
        showValidateControls={Boolean(
          !isBenchmark &&
            versioningEnabled &&
            !rowsLocked &&
            envId &&
            proofCounts,
        )}
        reproveCount={reproveCount}
      />
      {!isBenchmark && !rowsLocked && envId && !versioningEnabled && (
        <Typography sx={{ typography: "s3", color: "text.secondary", pb: 1 }}>
          Validating scenarios requires environment versioning.
        </Typography>
      )}
    </>
  );
}
