// The dashboard banner's text. Kept apart from ./explainer-sections so the
// dashboard shell does not load the Updates page copy.
// Fixed product copy only. Never render host-supplied messages, commands or URLs.

export const OPERATION_LABELS: Record<string, string> = {
  idle: "No operation reported",
  checking: "Checking releases",
  downloading: "Downloading images",
  backing_up: "Backing up",
  staged: "Staged, not applied",
  awaiting_initialization: "Awaiting production initialization",
  applying: "Applying update",
  verifying: "Verifying readiness",
  succeeded: "Operation succeeded",
  failed: "Operation failed",
  interrupted: "Operation interrupted",
  rolling_back: "Restoring prior images",
  rolled_back: "Prior images restored; review readiness",
  restoring: "Restoring the cold backup and previous version",
  restored: "Cold backup and previous version restored",
  recovery_required: "Manual recovery required; installed version unverified",
  blocked: "Operation blocked",
  unknown: "Operation state unknown",
};

export const ACTIVE_STATES = [
  "checking",
  "downloading",
  "backing_up",
  "applying",
  "verifying",
  "rolling_back",
  "restoring",
];

interface HostUpdateSnapshot {
  operation: { state: string };
  safety: { operator_action: string };
  discovery: { state: string; candidate_version?: string | null };
  download: { state: string; target_version?: string | null };
}

interface HostUpdateStatus {
  availability?: string;
  snapshot?: HostUpdateSnapshot | null;
  freshness?: string;
  progress_freshness?: string;
  discovery_freshness?: string;
}

export interface HostUpdateNoticeText {
  text: string;
  attention: boolean;
}

export function noticeForStatus(
  data: HostUpdateStatus | null | undefined,
): HostUpdateNoticeText | null {
  if (data?.availability !== "available" || !data.snapshot) return null;
  const { operation, safety, discovery, download } = data.snapshot;
  let text;
  let attention = false;
  if (
    safety.operator_action !== "none" ||
    [
      "failed",
      "interrupted",
      "blocked",
      "rolled_back",
      "recovery_required",
    ].includes(operation.state)
  ) {
    text = "Update needs host operator attention.";
    attention = true;
  } else if (["staged", "awaiting_initialization"].includes(operation.state)) {
    text = "Update staged, not applied. Host operator action required.";
    attention = true;
  } else if (ACTIVE_STATES.includes(operation.state)) {
    text = `Last reported: ${OPERATION_LABELS[operation.state].toLowerCase()}.`;
  } else if (download.state === "downloaded") {
    text = `Release ${download.target_version} downloaded, not installed.`;
  } else if (discovery.state === "available") {
    text = `Verified release ${discovery.candidate_version} available at the last check.`;
  } else {
    return null;
  }
  const old =
    data.freshness !== "fresh" ||
    (ACTIVE_STATES.includes(operation.state) &&
      data.progress_freshness !== "fresh") ||
    (discovery.state === "available" && data.discovery_freshness !== "fresh");
  return {
    text: old
      ? `${text} Report is stale or freshness is unknown; current state is unknown.`
      : text,
    attention,
  };
}
