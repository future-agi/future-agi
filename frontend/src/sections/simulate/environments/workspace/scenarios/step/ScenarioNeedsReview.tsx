import { useSnackbar } from "notistack";
import type { QualityReviewSummary } from "src/api/simulate-environments/scenarioQualityReview";
import { useValidateScenarios } from "src/api/simulate-environments/scenariosHooks";
import NeedsReviewMenu, {
  type DraftImportNoticeItem,
  type NeedsReviewMenuProps,
} from "../NeedsReviewMenu";
import { LIFECYCLE_COPY } from "../scenarios.constants";
import type { ScenarioAccess } from "./scenarioAccess";
import type { RunningValidation, ScenarioPage } from "./scenariosStep.types";
import useScenarioToasts from "./useScenarioToasts";

interface ScenarioNeedsReviewProps {
  envId: string;
  access: ScenarioAccess;
  proofCounts: ScenarioPage["proofCounts"];
  runningValidation?: RunningValidation;
  draftImports: DraftImportNoticeItem[];
  qualityReviewSummary: QualityReviewSummary | null;
  envVersionLabel: string | null;
  onReviewNotProved: () => void;
  onResumeImport: NeedsReviewMenuProps["onResumeDraftImport"];
  onOpenQualityReview: () => void;
}

// The toolbar's Needs review menu, and the validation it starts for every scenario not proved yet.
export default function ScenarioNeedsReview({
  envId,
  access: { versioningEnabled, editLocked, isBenchmark },
  proofCounts,
  runningValidation,
  draftImports,
  qualityReviewSummary,
  envVersionLabel,
  onReviewNotProved,
  onResumeImport,
  onOpenQualityReview,
}: ScenarioNeedsReviewProps) {
  const { enqueueSnackbar } = useSnackbar();
  const { surfaceValidationOutcome } = useScenarioToasts();
  const validateMutation = useValidateScenarios(envId);

  const validatableNotProvedCount =
    runningValidation?.to_prove ?? proofCounts?.not_proved ?? 0;

  const handleValidateNotProved = async () => {
    if (!envId || editLocked) return;
    try {
      const response = await validateMutation.mutateAsync({});
      surfaceValidationOutcome(response, validatableNotProvedCount);
    } catch {
      enqueueSnackbar(LIFECYCLE_COPY.validate.startFailed, {
        variant: "error",
      });
    }
  };

  if (!envId || !(versioningEnabled || draftImports.length > 0)) return null;
  return (
    <NeedsReviewMenu
      notProvedCount={isBenchmark ? 0 : proofCounts?.not_proved ?? 0}
      validatableCount={validatableNotProvedCount}
      validating={Boolean(runningValidation?.job_id)}
      onReviewNotProved={onReviewNotProved}
      onValidateNotProved={
        versioningEnabled && !editLocked && !isBenchmark
          ? () => void handleValidateNotProved()
          : undefined
      }
      draftImports={draftImports}
      onResumeDraftImport={onResumeImport}
      qualityReviewSummary={qualityReviewSummary}
      envVersionLabel={envVersionLabel}
      onOpenQualityReview={onOpenQualityReview}
    />
  );
}
