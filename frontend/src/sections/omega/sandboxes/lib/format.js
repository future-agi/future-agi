/**
 * Display helpers for sandbox values. They only re-format what the API
 * returned; a missing value renders as an em dash, never as a guess.
 */
export const EMPTY = "—";

const MINUTE = 60;
const HOUR = 60 * MINUTE;

export function formatCpus(cpus) {
  if (typeof cpus !== "number" || !Number.isFinite(cpus)) return EMPTY;
  const text = Number.isInteger(cpus) ? String(cpus) : String(+cpus.toFixed(2));
  return `${text} CPU`;
}

export function formatMemoryMb(memoryMb) {
  if (typeof memoryMb !== "number" || !Number.isFinite(memoryMb)) return EMPTY;
  if (memoryMb >= 1024 && memoryMb % 1024 === 0)
    return `${memoryMb / 1024} GiB`;
  return `${memoryMb} MiB`;
}

/** `{cpus, memoryMb}` -> "1 CPU · 512 MB"; null limits -> em dash. */
export function formatLimits(limits) {
  if (!limits) return EMPTY;
  return `${formatCpus(limits.cpus)} · ${formatMemoryMb(limits.memoryMb)}`;
}

export function formatBytes(bytes) {
  if (typeof bytes !== "number" || !Number.isFinite(bytes)) return EMPTY;
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${+(bytes / 1024).toFixed(1)} KiB`;
  if (bytes < 1024 ** 3) return `${+(bytes / 1024 ** 2).toFixed(1)} MiB`;
  return `${+(bytes / 1024 ** 3).toFixed(1)} GiB`;
}

/** Seconds in whole units, largest first: 45 -> "45 s", 5400 -> "1 h 30 min". */
export function formatDuration(seconds) {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0)
    return EMPTY;
  const s = Math.round(seconds);
  if (s < MINUTE) return `${s} s`;
  // The whole time is rounded first and split then: 3 h 59 min 40 s is 4 h,
  // not 3 h and 60 min.
  const minutes = Math.round(s / MINUTE);
  if (minutes < 60) return `${minutes} min`;
  if (minutes < 24 * 60) {
    const m = minutes % 60;
    return `${Math.floor(minutes / 60)} h${m ? ` ${m} min` : ""}`;
  }
  const hours = Math.round(s / HOUR);
  const h = hours % 24;
  return `${Math.floor(hours / 24)} d${h ? ` ${h} h` : ""}`;
}

export function formatMs(ms) {
  if (typeof ms !== "number" || !Number.isFinite(ms)) return EMPTY;
  return ms < 1000 ? `${Math.round(ms)} ms` : `${+(ms / 1000).toFixed(1)} s`;
}

function parse(iso) {
  const t = typeof iso === "string" ? Date.parse(iso) : NaN;
  return Number.isFinite(t) ? t : null;
}

/** "just now", "4 min ago", "3 h ago", "2 d ago". */
export function timeAgo(iso, now = Date.now()) {
  const t = parse(iso);
  if (t === null) return EMPTY;
  const seconds = Math.max(0, (now - t) / 1000);
  if (seconds < 45) return "just now";
  return `${formatDuration(seconds)} ago`;
}

/**
 * When the idle timeout will hibernate an active sandbox: "in 28 min",
 * "any moment" once due, em dash when the API gives no instant.
 */
export function hibernatesIn(iso, now = Date.now()) {
  const t = parse(iso);
  if (t === null) return EMPTY;
  const seconds = (t - now) / 1000;
  if (seconds <= 30) return "any moment";
  return `in ${formatDuration(seconds)}`;
}

export function formatDateTime(iso) {
  const t = parse(iso);
  if (t === null) return EMPTY;
  return new Date(t).toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/**
 * The exact instant with its time zone, shown on hover beside a relative
 * time: "Nov 10, 2026, 01:08:00 AM UTC". `timeZone` defaults to the viewer's.
 */
export function formatExactTime(iso, { timeZone } = {}) {
  const t = parse(iso);
  if (t === null) return EMPTY;
  return new Date(t).toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    timeZoneName: "short",
    ...(timeZone ? { timeZone } : {}),
  });
}

/** Shorten a long id for a cell, keeping both ends readable. */
export function shortId(id, keep = 8) {
  if (typeof id !== "string") return EMPTY;
  return id.length > keep * 2 + 1 ? `${id.slice(0, keep)}…${id.slice(-4)}` : id;
}

const STATE_LABELS = {
  active: "Running",
  hibernated: "Hibernated",
  recovery_required: "Needs recovery",
  destroyed: "Deleted",
  paused: "Paused",
};

/**
 * The state to show. The server says "paused"; an older one says "active" and
 * gives only the time of the pause (`pausedAt`).
 */
export function sandboxState(sandbox) {
  if (sandbox?.state === "active" && sandbox.pausedAt) return "paused";
  return sandbox?.state;
}

const RESUMABLE = new Set(["hibernated", "paused", "recovery_required"]);

/**
 * Why the reader may not work in a sandbox that they can see, in the server's
 * words, or null. An older server does not say it.
 */
export const operateRefusal = (sandbox) =>
  sandbox.actions?.operate?.available === false
    ? sandbox.actions.operate.reason || "You can't work in this sandbox."
    : null;

/**
 * Whether the page offers Resume: not for a sandbox of an agent run, nor where
 * the server refuses it to the reader.
 */
export const mayResume = (sandbox) =>
  !sandbox.readOnly &&
  !operateRefusal(sandbox) &&
  RESUMABLE.has(sandboxState(sandbox));

export function stateLabel(state) {
  return STATE_LABELS[state] || state || EMPTY;
}

const RUNTIME_LABELS = {
  container: "Container",
  local_process: "Local process",
};

export function runtimeLabel(kind) {
  return RUNTIME_LABELS[kind] || kind || EMPTY;
}

/** With the network on, what it may reach is in its policy (./networkPolicy.js). */
const NETWORK_LABELS = {
  none: "Off",
  full: "On",
  host: "Host network",
};

export function networkLabel(network) {
  return NETWORK_LABELS[network] || EMPTY;
}

/**
 * What each recorded action reads as: when it was done, after "Tried to", and
 * when only its beginning is known.
 */
const VERBS = {
  "sandbox.create": ["Created", "create it"],
  "sandbox.restore": ["Restored from a snapshot", "restore a snapshot"],
  "sandbox.update": ["Settings changed", "change the settings"],
  "sandbox.resize": ["Changed the size", "change the size"],
  "sandbox.start": ["Container started", "start the container"],
  "sandbox.exec": [
    "Ran a command",
    "run a command",
    "Sent a command, and its end is not known",
  ],
  "sandbox.exec.cancel": ["Cancelled a command", "cancel a command"],
  "sandbox.exec.signal": [
    "Sent a signal to a command",
    "send a signal to a command",
  ],
  "sandbox.exec.stdin": ["Sent input to a command", "send input to a command"],
  "sandbox.computer_pipe": [
    "Ran a command",
    "run a command",
    "Sent a command, and its end is not known",
  ],
  "sandbox.code": [
    "Ran code",
    "run code",
    "Sent code, and its end is not known",
  ],
  "sandbox.code.context.create": [
    "Started a code session",
    "start a code session",
  ],
  "sandbox.code.context.restart": [
    "Restarted a code session",
    "restart a code session",
  ],
  "sandbox.code.context.remove": ["Ended a code session", "end a code session"],
  "sandbox.startService": ["Started a service", "start a service"],
  "sandbox.stopService": ["Stopped a service", "stop a service"],
  "sandbox.previewToken": ["Made a preview link", "make a preview link"],
  "sandbox.file.write": ["Wrote a file", "write a file"],
  "sandbox.file.upload": ["Uploaded a file", "upload a file"],
  "sandbox.file.download": ["Downloaded a file", "download a file"],
  "sandbox.file.delete": [
    "Deleted a file or folder",
    "delete a file or folder",
  ],
  "sandbox.file.move": ["Renamed or moved", "rename or move"],
  "sandbox.file.mkdir": ["Created a folder", "create a folder"],
  "sandbox.artifact.read": [
    "Read a file from the agent's computer",
    "read a file from the agent's computer",
  ],
  "sandbox.artifact.archive": [
    "Downloaded a folder from the agent's computer",
    "download a folder from the agent's computer",
  ],
  "sandbox.storage.cleanup": [
    "Cleared temporary files",
    "clear temporary files",
  ],
  "sandbox.snapshot": ["Took a snapshot", "take a snapshot"],
  "sandbox.snapshot.delete": ["Deleted a snapshot", "delete a snapshot"],
  "network-policy": ["Changed the network rules", "change the network rules"],
  "sandbox.pause": ["Paused", "pause it"],
  "sandbox.hibernate": ["Hibernated", "hibernate it"],
  "sandbox.hibernate-refused": [
    "Stopped, with its files where they are",
    "hibernate it; it was stopped, and its files stay where they are",
  ],
  "sandbox.resume": ["Resumed", "resume it"],
  "sandbox.stop-intent": ["Emergency stop", "stop it in an emergency"],
  "sandbox.stop-kept-in-place": [
    "Emergency stop: the files were kept, without a snapshot",
    "keep the files in an emergency stop",
  ],
  "sandbox.destroy": ["Deleted", "delete it"],
};

/**
 * A recorded action in words. `done` is false for one that did not happen, for
 * example because the server refused it, and null when nobody knows. One without
 * words yet reads as "Other activity": its internal name says nothing to a reader.
 */
export function verbLabel(verb, done = true) {
  if (!Object.hasOwn(VERBS, verb ?? "")) return "Other activity";
  const [past, tried, unknown] = VERBS[verb];
  if (done === null && unknown) return unknown;
  return done ? past : `Tried to ${tried}`;
}

const DELETE_SOME =
  "Delete files it does not need, for example node_modules or a cache.";

/**
 * Why the files of a sandbox could not be saved, and what helps, from the
 * `detail` of its `sandbox.hibernate-refused` line. `limit` is a number of
 * files or of bytes; null for a reason that has no words here.
 */
export function notSavedReason(detail) {
  const { reason, limit } = detail ?? {};
  const known = Number.isFinite(limit);
  const count = known ? limit.toLocaleString("en-US") : "";
  const size = known ? formatBytes(limit) : "";
  switch (reason) {
    case "too_many_files":
      return [
        known
          ? `It holds more than ${count} files, the most that can be saved.`
          : "It holds more files than can be saved.",
        DELETE_SOME,
      ];
    case "file_too_large":
      return [
        known
          ? `It holds a file larger than ${size}, the most that can be saved in one file.`
          : "It holds a file that is too large to be saved.",
        "Delete, split or compress that file.",
      ];
    case "file_name":
      return [
        "It holds a file with a backslash or a control character in its name, and such a name can't be saved.",
        "Rename or delete that file.",
      ];
    case "file_name_not_text":
      return [
        "It holds a file, folder or link whose name is not UTF-8 text, and such a name can't be saved.",
        "Rename or delete that file, folder or link.",
      ];
    case "too_large_when_it_wakes":
      return [
        known
          ? `Its files would take more than the ${size} it has after hibernation.`
          : "Its files would take more space than it has after hibernation.",
        DELETE_SOME,
      ];
    case "too_many_when_it_wakes":
      return [
        known
          ? `It holds more files and folders than the ${count} that fit into it after hibernation.`
          : "It holds more files and folders than fit into it after hibernation.",
        DELETE_SOME,
      ];
    default:
      return null;
  }
}
