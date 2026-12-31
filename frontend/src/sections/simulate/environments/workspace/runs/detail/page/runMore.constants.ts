import type { RunExportFormat } from "src/api/simulate-environments/exportRun";
import { FIX_WITH_CODING_AGENT } from "../fixmyagent/codingAgentBrief";

// The run header's More actions menu.
export const RUN_MORE_COPY: {
  action: string;
  codingAgent: string;
  codingAgentHint: string;
  export: Record<RunExportFormat, { label: string; hint: string }>;
  exportBlocked: Record<"loadError" | "live" | "exporting", string>;
} = {
  action: "More actions",
  codingAgent: FIX_WITH_CODING_AGENT,
  codingAgentHint: "A brief for Claude Code, Cursor or Codex",
  export: {
    csv: {
      label: "Export CSV",
      hint: "Filtered calls and evaluation scores as CSV",
    },
    rlds_jsonl: {
      label: "Export RLDS (JSONL)",
      hint: "Step-level visual trajectories as RLDS JSONL",
    },
    sft_jsonl: {
      label: "Export SFT (JSONL)",
      hint: "Measured episodes formatted for supervised fine-tuning",
    },
  },
  exportBlocked: {
    loadError: "This run couldn’t be loaded.",
    live: "Wait for this run to finish before exporting.",
    exporting: "Exporting…",
  },
};
