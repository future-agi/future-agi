import EvidenceReviewDrawer from "../../../evidence/EvidenceReviewDrawer";
import AddScenariosDrawer from "../AddScenariosDrawer";
import type { ScenarioEnv } from "./scenariosStep.types";
import type { ScenarioImports } from "./useScenarioImports";

interface ScenarioImportDrawersProps {
  env: ScenarioEnv;
  evidenceEnvId: string | null;
  imports: ScenarioImports;
}

// The open import's review, and the Add scenarios drawer that starts one.
export default function ScenarioImportDrawers({
  env,
  evidenceEnvId,
  imports,
}: ScenarioImportDrawersProps) {
  return (
    <>
      {imports.importId && evidenceEnvId ? (
        <EvidenceReviewDrawer
          envId={evidenceEnvId}
          importId={imports.importId}
          open
          onClose={imports.closeImport}
        />
      ) : null}
      <AddScenariosDrawer
        open={imports.addOpen}
        onClose={() => imports.closeAdding()}
        env={env}
        onImported={imports.closeAdding}
        resumeImportId={imports.resumeId}
      />
    </>
  );
}
