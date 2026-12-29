// The contract between the Add scenarios drawer and each source's panel. A
// panel picks its sources, then shows the shared Draft settings step; the
// drawer owns the hand-off from the outside shortcuts (Observe, Datasets,
// Error Feed issues, and Run results).
// The create body's own types come from the generated contract.

import type { ObserveKind } from "src/api/simulate-environments/evidenceReview";
import type {
  EvidenceDatasetColumnsApiRoles,
  EvidenceErrorFeedPickApi,
  EvidenceImportCreateApiGoal,
  EvidenceImportCreateApiSourceKind,
  EvidenceImportCreateApiStartingData,
  EvidenceSelectionApi,
  EvidenceTranscriptInputApi,
} from "src/generated/api-contracts/api.schemas";
import { paths } from "src/routes/paths";

export type ImportKind = EvidenceImportCreateApiSourceKind;
export type { ObserveKind };

// The tiles of the drawer, by id.
export type SourceId =
  | "observe"
  | "error-feed"
  | "failing"
  | "dataset"
  | "files";

// The workspace environment, as ScenariosStep holds it.
export interface SourcePanelEnv {
  id: string;
  name: string;
  testSubject?: { id: string; name: string | null } | null;
  allowProductionScenarios?: boolean;
}

// Every source matching an Observe filter, sent as is in place of ids.
export type ObserveSelection = EvidenceSelectionApi;

// The Insights topic the picks came from. It is kept with the import, so the
// topic's page finds the tests its sessions became; `filters` says in words
// what that page was narrowed to.
export interface PickedTopic {
  // None for a topic of a saved report: it has no page that finds them again.
  topic_id?: string;
  name: string;
  filters?: string;
  // Which of the picks are the topic's, where others were picked beside them.
  source_ids?: string[];
}

export interface ObservePreselect {
  kind?: ObserveKind;
  projectId?: string;
  ids?: string[];
  selection?: ObserveSelection;
  fromObserve?: boolean;
  topic?: PickedTopic;
  // The days the picks are from, so the list can show them.
  window?: { start: string; end: string };
}

export interface ErrorFeedPreselect {
  clusterId?: string;
}

export interface FailingCasePreselect {
  runId?: string;
}

// Rows picked on the Datasets page, or a file the upload panel just made
// into a dataset. With selectedAllRows, rowIds are the rows left out.
export interface DatasetPreselect {
  datasetId: string;
  rowIds?: string[];
  selectedAllRows?: boolean;
}

export interface SourcePanelProps<P = unknown> {
  env: SourcePanelEnv;
  preselected?: P | null;
  allowProductionScenarios?: boolean;
  // The import is created and drafting started.
  onCreated: (importId: string) => void;
  // Shows another tile's panel in place of this one, still in the drawer.
  onSelectSource: (id: SourceId, preselected?: unknown) => void;
  onClose: () => void;
  // The drawer's pinned footer: the panel's one primary action renders there
  // through PanelFooter.
  footer: HTMLElement | null;
}

// What each column of a dataset becomes in the scenario.
export type ColumnRole = EvidenceDatasetColumnsApiRoles[string];

export type TranscriptInput = EvidenceTranscriptInputApi;

export interface ObservePicks {
  count: number;
  projectId: string;
  projectName: string;
  ids?: string[];
  selection?: ObserveSelection;
  simulated?: boolean;
  topic?: PickedTopic;
}

export interface ErrorFeedPicks {
  count: number;
  projectId: string;
  projectName: string;
  picks: EvidenceErrorFeedPickApi[];
  issueIds: string[];
}

export interface FailingCasePicks {
  count: number;
  runId: string;
  runNumber: number;
  scenarioKeys: string[];
  scenarioNames: string[];
}

export interface DatasetPicks {
  count: number;
  datasetId: string;
  datasetName: string;
  // With selectedAllRows, the rows left out.
  rowIds: string[];
  selectedAllRows: boolean;
  roles: Record<string, ColumnRole>;
}

export interface TranscriptPicks {
  count: number;
  transcripts: TranscriptInput[];
  names: string[];
  production: boolean;
}

export type DraftGoal = EvidenceImportCreateApiGoal;
export type StartingData = EvidenceImportCreateApiStartingData;

// The hand-off from the outside shortcuts: `?add=` names the tile, and the
// picks travel in router state or query params.
export const ADD_PARAM = "add";
export const HANDOFF_PARAMS = [
  ADD_PARAM,
  "kind",
  "dataset",
  "issue",
  "run",
] as const;

// Where Observe picks land: the environment's Add scenarios drawer, on "From
// production", with the picks in router state. A filter does not fit in a
// URL, so a reload keeps the tile and loses the picks.
export const handoffTarget = (envId: string, kind: ObserveKind) =>
  `${paths.dashboard.simulate.environments.workspaceTab(envId, "scenarios")}&${ADD_PARAM}=production&kind=${kind}`;

const ADD_TO_SOURCE: Record<string, SourceId> = {
  production: "observe",
  observe: "observe",
  "error-feed": "error-feed",
  failing: "failing",
  dataset: "dataset",
  upload: "files",
};

const OBSERVE_KINDS: ReadonlySet<string> = new Set([
  "session",
  "trace",
  "call",
]);

export interface Handoff {
  source: SourceId;
  preselected:
    | ObservePreselect
    | ErrorFeedPreselect
    | FailingCasePreselect
    | DatasetPreselect
    | null;
}

interface RouterState {
  source?: string;
  projectId?: string;
  kind?: string;
  ids?: string[];
  selection?: ObserveSelection;
  topic?: PickedTopic;
  window?: { start: string; end: string };
  row_ids?: string[];
  selected_all_rows?: boolean;
}

export function readHandoff(
  params: URLSearchParams,
  state: unknown,
): Handoff | null {
  const source = ADD_TO_SOURCE[params.get(ADD_PARAM) ?? ""];
  if (!source) return null;
  const routed = (
    state && typeof state === "object" ? state : {}
  ) as RouterState;
  if (source === "dataset") {
    const datasetId = params.get("dataset");
    if (!datasetId) return { source, preselected: null };
    const fromPage = routed.source === "dataset";
    return {
      source,
      preselected: {
        datasetId,
        rowIds: fromPage ? routed.row_ids ?? [] : [],
        selectedAllRows: fromPage ? Boolean(routed.selected_all_rows) : false,
      },
    };
  }
  if (source === "error-feed") {
    const clusterId = params.get("issue") || undefined;
    return {
      source,
      preselected: clusterId ? { clusterId } : null,
    };
  }
  if (source === "failing") {
    const runId = params.get("run") || undefined;
    return {
      source,
      preselected: runId ? { runId } : null,
    };
  }
  if (source === "observe") {
    const kindParam = routed.kind ?? params.get("kind") ?? "";
    const kind = OBSERVE_KINDS.has(kindParam)
      ? (kindParam as ObserveKind)
      : undefined;
    if (routed.source !== "observe")
      return { source, preselected: kind ? { kind } : null };
    return {
      source,
      preselected: {
        kind,
        projectId: routed.projectId,
        ids: routed.ids,
        selection: routed.selection,
        fromObserve: Boolean(routed.ids?.length || routed.selection),
        ...(routed.topic ? { topic: routed.topic } : {}),
        ...(routed.window ? { window: routed.window } : {}),
      },
    };
  }
  return { source, preselected: null };
}
