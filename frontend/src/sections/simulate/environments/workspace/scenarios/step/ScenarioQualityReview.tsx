import { useState } from "react";
import {
  useSetScenarioQualityReview,
  type QualityReviewCounts,
} from "src/api/simulate-environments/scenarioQualityReview";
import QualityReviewDrawer, {
  type QualityReviewScenarioItem,
  type QualityReviewUpdatePayload,
} from "../QualityReviewDrawer";
import type { ScenarioRow } from "./scenariosStep.types";

interface ScenarioQualityReviewProps {
  envId: string;
  open: boolean;
  onClose: () => void;
  rows: ScenarioRow[];
  items: QualityReviewScenarioItem[];
  totalScenarioCount: number;
  counts: QualityReviewCounts | null;
  locked: boolean;
  onOpenRow: (row: ScenarioRow) => void;
}

// The quality review drawer and the review it saves. Mounted while closed, so a save still running when it closes
// finishes here.
export default function ScenarioQualityReview({
  envId,
  open,
  onClose,
  rows,
  items,
  totalScenarioCount,
  counts,
  locked,
  onOpenRow,
}: ScenarioQualityReviewProps) {
  const setQualityReview = useSetScenarioQualityReview(envId);
  const [savingQualityKey, setSavingQualityKey] = useState<string | null>(null);
  const [qualityError, setQualityError] = useState<string | null>(null);

  const closeQualityReview = () => {
    onClose();
    setQualityError(null);
  };

  // Rows save side by side and a mutation only follows its latest call, so a failure is kept here.
  const handleUpdateQualityReview = async ({
    scenarioKey,
    status,
    note,
  }: QualityReviewUpdatePayload) => {
    setSavingQualityKey(scenarioKey);
    setQualityError(null);
    try {
      await setQualityReview.mutateAsync({ scenarioKey, status, note });
    } catch {
      setQualityError("Couldn't save quality review. Try again.");
    } finally {
      setSavingQualityKey(null);
    }
  };

  return (
    <QualityReviewDrawer
      open={open}
      onClose={closeQualityReview}
      items={items}
      totalScenarioCount={totalScenarioCount}
      qualityReviewCounts={counts}
      locked={locked}
      savingScenarioKey={savingQualityKey}
      errorMessage={qualityError}
      onUpdateReview={(payload) => void handleUpdateQualityReview(payload)}
      onOpenScenario={(scenarioKey) => {
        const target = rows.find((row) => row.scenarioKey === scenarioKey);
        if (target) {
          closeQualityReview();
          onOpenRow(target);
        }
      }}
    />
  );
}
