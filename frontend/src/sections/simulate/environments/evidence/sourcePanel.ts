// The contract between the Add scenarios drawer and each source's panel. A
// panel picks its sources, then shows the shared Draft settings step; the
// drawer owns the hand-off from the outside shortcuts (Observe, Datasets).
// The create body's own types come from the generated contract.

import type {
  EvidenceDatasetColumnsApiRoles,
  EvidenceImportCreateApiGoal,
  EvidenceImportCreateApiSourceKind,
  EvidenceImportCreateApiStartingData,
  EvidenceSelectionApi,
  EvidenceTranscriptInputApi,
} from "src/generated/api-contracts/api.schemas";

export type ImportKind = EvidenceImportCreateApiSourceKind;
export type ObserveKind = Exclude<ImportKind, "dataset" | "transcript">;

// The tiles of the drawer, by id.
export type SourceId = "observe" | "dataset" | "files";

// The workspace environment, as ScenariosStep holds it.
export interface SourcePanelEnv {
  id: string;
  name: string;
  testSubject?: { id: string; name: string | null } | null;
}

// Every source matching an Observe filter, sent as is in place of ids.
export type ObserveSelection = EvidenceSelectionApi;

export interface ObservePreselect {
  kind?: ObserveKind;
  projectId?: string;
  ids?: string[];
  selection?: ObserveSelection;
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
}

export interface DatasetPicks {
  count: number;
  datasetId: string;
  datasetName: string;
  isProduction: boolean;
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
// picks travel in router state, so a reload keeps the tile but not the picks.
export const ADD_PARAM = "add";
export const HANDOFF_PARAMS = [ADD_PARAM, "kind", "dataset"] as const;

const ADD_TO_SOURCE: Record<string, SourceId> = {
  production: "observe",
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
  preselected: ObservePreselect | DatasetPreselect | null;
}

interface RouterState {
  source?: string;
  projectId?: string;
  kind?: string;
  ids?: string[];
  selection?: ObserveSelection;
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
      },
    };
  }
  return { source, preselected: null };
}
