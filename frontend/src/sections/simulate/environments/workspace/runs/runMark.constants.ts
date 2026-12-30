type MarkKind = "bridge" | "baseline";

// Marking a finished run, and what the mark says wherever the run is listed.
export const RUN_MARK_COPY: {
  clear: string;
  saved: Record<MarkKind | "none", string>;
  label: Record<MarkKind, string>;
  markAs: Record<MarkKind, string>;
  hint: Record<MarkKind, string>;
  tip: Record<MarkKind, string>;
  icon: Record<MarkKind, string>;
} = {
  clear: "Clear mark",
  saved: {
    bridge: "Marked as a bridge run",
    baseline: "Marked as a new baseline",
    none: "Mark cleared",
  },
  label: { bridge: "Bridge run", baseline: "New baseline" },
  markAs: { bridge: "Mark as bridge run", baseline: "Mark as new baseline" },
  hint: {
    bridge: "Same agent on newer versions, to link old and new scores",
    baseline: "Compare later runs with this one",
  },
  tip: {
    bridge: "The same agent on newer versions, so old and new scores link up.",
    baseline: "Later runs are compared with this one.",
  },
  icon: {
    bridge: "solar:transfer-horizontal-linear",
    baseline: "solar:flag-linear",
  },
};
