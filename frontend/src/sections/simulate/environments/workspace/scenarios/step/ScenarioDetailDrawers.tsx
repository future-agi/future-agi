import {
  useMemo,
  type ComponentProps,
  type ComponentType,
  type Dispatch,
  type SetStateAction,
} from "react";
import { useSnackbar } from "notistack";
import { refusalText } from "../../evals/refusalText";
import ScenarioDrawerJs from "../ScenarioDrawer";
import ScenarioEditor from "../ScenarioEditor";
import type { ScenarioAccess } from "./scenarioAccess";
import useScenarioToasts from "./useScenarioToasts";
import type {
  AmendBody,
  AmendScenarios,
  ScenarioEnv,
  ScenarioLifecycle,
  ScenarioPage,
  ScenarioRow,
} from "./scenariosStep.types";

// Its `worldSurface = null` default reads as the type `null` from here.
const ScenarioDrawer = ScenarioDrawerJs as unknown as ComponentType<
  Omit<ComponentProps<typeof ScenarioDrawerJs>, "worldSurface"> & {
    worldSurface: object | null;
  }
>;

interface ScenarioDetailDrawersProps {
  env: ScenarioEnv;
  access: ScenarioAccess;
  pageData: ScenarioPage;
  amend: AmendScenarios;
  // The row opened in full from the table.
  openRow: ScenarioRow | null;
  setOpenRow: Dispatch<SetStateAction<ScenarioRow | null>>;
  // The row open in the editor.
  editing: ScenarioRow | null;
  setEditing: (row: ScenarioRow | null) => void;
  onRemove: (id: string) => void;
  onToggleMustPass?: (row: ScenarioRow) => void;
}

// One scenario in full, and its editor.
export default function ScenarioDetailDrawers({
  env,
  access: { isBenchmark, editLocked, versioningEnabled },
  pageData,
  amend,
  openRow,
  setOpenRow,
  editing,
  setEditing,
  onRemove,
  onToggleMustPass,
}: ScenarioDetailDrawersProps) {
  const { enqueueSnackbar } = useSnackbar();
  const { surfaceReceipts } = useScenarioToasts();
  // The open drawer reads the row from the current list, so a Validate or archive shows there too; a row the list
  // no longer shows keeps the copy it was opened with.
  const drawerRow = openRow
    ? pageData.rows.find((one) => one.id === openRow.id) ?? openRow
    : null;
  // The editor offers every noise bed the backend serves, not only the ones the suite already uses.
  const noiseOptions = useMemo(
    () => pageData.scenarioEditing?.noise_choices ?? [],
    [pageData.scenarioEditing],
  );

  // Edits route through the amend route as set_field / set_persona ops (the
  // editor emits only the changed writable fields). A refused receipt surfaces
  // its `why`; a success invalidates the list + coverage so the row updates.
  // Resolves to { refused, failed } so the editor can stay open on a refusal.
  const saveScenario = async ({ changes, rework }: AmendBody) => {
    try {
      const data = await amend.mutateAsync({ rework, changes });
      surfaceReceipts(data, "Saved");
      const refused = (data?.receipts || []).filter(
        (one) => one.outcome === "refused",
      );
      return { refused, failed: false };
    } catch (error) {
      const message = refusalText(error, "Couldn't save. Try again");
      enqueueSnackbar(message, { variant: "error" });
      return { refused: [], failed: true, error: message };
    }
  };

  return (
    <>
      <ScenarioDrawer
        envId={env?.id}
        worldSurface={env?.worldSurface || null}
        isBenchmark={isBenchmark}
        onLifecycleChange={(lifecycle: ScenarioLifecycle | null) =>
          setOpenRow((prev) =>
            prev && lifecycle ? { ...prev, lifecycle } : prev,
          )
        }
        row={drawerRow}
        onClose={() => setOpenRow(null)}
        onEdit={(row: ScenarioRow) => {
          setOpenRow(null);
          setEditing(row);
        }}
        onRemove={
          !editLocked
            ? (id: string) => {
                setOpenRow(null);
                onRemove(id);
              }
            : undefined
        }
        onToggleMustPass={onToggleMustPass}
        mustPassDisabled={amend.isPending}
        locked={editLocked}
        versioned={versioningEnabled}
        testConditions={
          !!pageData.scenarioEditing?.editable_fields?.includes("faults")
        }
      />
      <ScenarioEditor
        open={!!editing}
        onClose={() => setEditing(null)}
        row={editing}
        onSave={saveScenario}
        saveBlocked={amend.isPending}
        scenarioEditing={pageData.scenarioEditing}
        noiseOptions={noiseOptions}
        levelLabels={pageData.levelLabels}
        env={env}
        privateFields={pageData.privateFields}
      />
    </>
  );
}
