import { useOptimizationAccess } from "src/hooks/useOptimizationAccess";
import { useNavigate } from "react-router-dom";
import { Button } from "@mui/material";

import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import type { useOptimizationRuns } from "src/api/simulate-environments/runDetail";
import SectionCard from "../../../../components/SectionCard";
import OptimizationRunsList from "../fixmyagent/OptimizationRunsList";

interface RunTrialsTabProps {
  testId: string;
  executionId: string;
  runs: ReturnType<typeof useOptimizationRuns>["runs"];
  isLoading: boolean;
  onLaunch: () => void;
}

export default function RunTrialsTab({
  testId,
  executionId,
  runs,
  isLoading,
  onLaunch,
}: RunTrialsTabProps) {
  const runAccess = useOptimizationAccess();
  const navigate = useNavigate();
  const openOptimization = (row: { id: string }) =>
    navigate(
      `${paths.dashboard.simulate.test}/${testId}/${executionId}/${row.id}`,
    );

  return (
    <SectionCard
      title="Self-improvement runs"
      subtitle="Optimizations launched against this run"
      action={
        <Button
          variant="outlined"
          size="small"
          disabled={runAccess.blocked}
          onClick={onLaunch}
          startIcon={<Iconify icon="solar:magic-stick-3-linear" width={14} />}
        >
          {runAccess.label("Launch optimization")}
        </Button>
      }
      sx={{ border: "none" }}
    >
      <OptimizationRunsList
        runs={runs}
        isLoading={isLoading}
        onOpen={openOptimization}
      />
    </SectionCard>
  );
}
