import type {
  LiveScenarioTurnApiRole,
  LiveTurnToolCallApi,
  LiveTurnToolCallApiStatus,
} from "src/generated/api-contracts/api.schemas";

// The shapes `buildCallTimeline` returns: that module is plain JS, so its turns
// and markers would otherwise be `any` here.

export interface CallTurn {
  id: string;
  index: number;
  turn: number;
  role: LiveScenarioTurnApiRole;
  laneId: string;
  participant: string;
  text: string;
  start: number;
  end: number;
  displayEnd: number;
  hasExactEnd: boolean;
  truncated: boolean;
  interrupted: boolean;
  hasError: boolean;
  toolCalls: LiveTurnToolCallApi[];
  handoff: { from: string; to: string; reason: string | null } | null;
}

export interface CallWorker {
  id: string;
  name: string;
  channel: string;
  start: number | null;
  end: number | null;
  hasError: boolean;
  returned: boolean;
  turnCount: number;
  handoffCount: number;
  ticks: {
    id: string;
    at: number;
    label: string;
    isError: boolean;
    status: LiveTurnToolCallApiStatus;
  }[];
}

export type CallLane = { id: string; label: string; height: number } & (
  | { role: "worker"; worker: CallWorker }
  | { role: "caller" | "agent" | "system" }
);

export type CallLaneRow = CallLane & { y: number; cy: number };

interface MarkerBase {
  id: string;
  at: number;
  turnIndex: number;
  turnId: string;
  label: string;
  laneId?: string;
}

export interface PauseMarker extends MarkerBase {
  kind: "pause";
  to: number;
  textPreview: string;
}

export interface CutinMarker extends MarkerBase {
  kind: "cutin";
  textPreview: string;
}

export interface ToolMarker extends MarkerBase {
  kind: "flag" | "tool";
  toolCall: LiveTurnToolCallApi;
}

export interface HandoffMarker extends MarkerBase {
  kind: "handoff" | "return";
  fromLaneId: string;
  toLaneId: string;
  from: string;
  to: string;
  reason: string | null;
}

export type CallMarker = PauseMarker | CutinMarker | ToolMarker | HandoffMarker;

export interface CallTimelineData {
  turns: CallTurn[];
  lanes: CallLane[];
  workers: CallWorker[];
  markers: CallMarker[];
  navigableFlags: CallMarker[];
  errorFlagCount: number;
  total: number;
}
