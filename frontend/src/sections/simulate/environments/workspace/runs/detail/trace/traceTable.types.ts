import type { Dispatch, SetStateAction } from "react";

// A row of the calls table as mapCallRow maps it, as far as the table's own
// parts read it: one scenario with its trials, or one call.
export interface TraceTask {
  id: string;
  scenario?: string | null;
  sourceScenarioKey?: string | null;
  executionStatus?: string | null;
  simulationCallType?: string | null;
  trials?: { callId?: string | null }[] | null;
}

export interface TraceGroup {
  label: string;
  count: number;
  rows: TraceTask[];
}

// A column with a score of its own: an evaluation, or a sub-goal's result.
export interface ScoredColumn {
  id: string;
  name: string;
  kind?: string;
  subjectKind?: string;
  subject?: string;
  workerId?: string;
}

// Which groups are open: `all` while Expand all is on, plus the labels opened.
export interface GroupView {
  all: boolean;
  expanded: Set<string>;
}

export type SetGroupView = Dispatch<SetStateAction<GroupView>>;

// One value list per filtered field.
export type TraceFilters = Record<string, string[]>;

// What the table needs to show and change the ticks of its rows.
export interface TableSelection {
  isSelected: (id: string) => boolean;
  canSelect: (task: TraceTask) => boolean;
  onToggle: (task: TraceTask) => void;
  onTogglePage: (checked: boolean) => void;
  groupState: (group: TraceGroup) => {
    selectable: boolean;
    checked: boolean;
    indeterminate: boolean;
  };
  onToggleGroup: (group: TraceGroup) => void;
  pageChecked: boolean;
  pageIndeterminate: boolean;
  pageSelectable: boolean;
}
