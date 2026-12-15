export type UnfinishedReasonCode =
  | "stopped"
  | "timed_out"
  | "usage_limit"
  | "platform_error"
  | "could_not_start"
  | "not_started"
  | "other";

export interface UnfinishedReasonItem {
  reason: string;
  count: number;
}

export interface UnfinishedSummary {
  count: number;
  total: number;
  reasons: UnfinishedReasonItem[];
  resumable: boolean;
}

export interface UnfinishedReasonMeta {
  icon: string;
  phrase: string;
}

export const UNFINISHED_REASONS: Record<
  UnfinishedReasonCode,
  UnfinishedReasonMeta
> = {
  stopped: {
    icon: "solar:stop-circle-linear",
    phrase: "stopped when the run was stopped",
  },
  timed_out: {
    icon: "solar:hourglass-linear",
    phrase: "cut off when the run reached its time limit",
  },
  usage_limit: {
    icon: "solar:wallet-linear",
    phrase: "not run: your organization reached its usage limit",
  },
  platform_error: {
    icon: "solar:cloud-cross-linear",
    phrase: "ended by a platform error",
  },
  could_not_start: {
    icon: "solar:plug-circle-linear",
    phrase: "could not start: the agent or environment did not respond",
  },
  not_started: {
    icon: "solar:skip-next-linear",
    phrase: "never started",
  },
  other: {
    icon: "solar:question-circle-linear",
    phrase: "ended for another reason",
  },
};

export function unfinishedReasonMeta(reason: string): UnfinishedReasonMeta {
  if (Object.prototype.hasOwnProperty.call(UNFINISHED_REASONS, reason)) {
    return UNFINISHED_REASONS[reason as UnfinishedReasonCode];
  }
  return UNFINISHED_REASONS.other;
}

export function unfinishedTooltipLines(
  unfinished: UnfinishedSummary,
): string[] {
  const unit = unfinished.total === 1 ? "call" : "calls";
  const header = `${unfinished.count} of ${unfinished.total} ${unit} did not finish`;
  const reasonLines = (unfinished.reasons || []).map(
    (item) => `· ${item.count} ${unfinishedReasonMeta(item.reason).phrase}`,
  );
  const footer = unfinished.resumable
    ? "Resume them or run again. Click to open the run."
    : "Run them again. Click to open the run.";
  return [header, ...reasonLines, footer];
}

export function unfinishedAriaLabel(unfinished: UnfinishedSummary): string {
  return unfinishedTooltipLines(unfinished).join(". ");
}
