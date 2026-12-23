import { runnableScenarioKey } from "src/api/simulate-environments/scenarioSelection";
import BulkSuitePopover from "../BulkSuitePopover";
import BulkTagMenu from "../BulkTagMenu";
import type {
  ResolveSelection,
  ScenarioSelection,
} from "./scenariosStep.types";
import type { ScenarioSuites } from "./useScenarioSuites";

interface ScenarioSelectionMenusProps {
  envId: string;
  sel: ScenarioSelection;
  resolveSelection: ResolveSelection;
  suites: ScenarioSuites;
  tagAnchor: HTMLElement | null;
  suiteAnchor: HTMLElement | null;
  onCloseTag: () => void;
  onCloseSuite: () => void;
  onSelectSuite: (suiteId: string) => void;
}

// The selection bar's Tag and Add to suite menus. Finishing either drops the selection.
export default function ScenarioSelectionMenus({
  envId,
  sel,
  resolveSelection,
  suites,
  tagAnchor,
  suiteAnchor,
  onCloseTag,
  onCloseSuite,
  onSelectSuite,
}: ScenarioSelectionMenusProps) {
  if (!envId) return null;
  return (
    <>
      <BulkTagMenu
        envId={envId}
        anchorEl={tagAnchor}
        onClose={onCloseTag}
        count={sel.count}
        resolveRows={() =>
          resolveSelection((row) => ({
            key: runnableScenarioKey(row),
            tags: Array.isArray(row.tags) ? row.tags : [],
          }))
        }
        onDone={() => {
          onCloseTag();
          sel.reset();
        }}
      />
      <BulkSuitePopover
        envId={envId}
        anchorEl={suiteAnchor}
        suites={suites.namedSuites}
        loading={suites.loading}
        count={sel.count}
        resolveKeys={() => resolveSelection(runnableScenarioKey)}
        onSelectSuite={onSelectSuite}
        onClose={onCloseSuite}
        onDone={() => {
          onCloseSuite();
          sel.reset();
        }}
      />
    </>
  );
}
