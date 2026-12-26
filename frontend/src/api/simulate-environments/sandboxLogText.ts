export const LOG_KEPT_DAYS = 30;

interface LogLine {
  ts?: string | null;
  t?: number | null;
  level?: string | null;
  source?: string | null;
  text?: string | null;
}

interface LogStep {
  label?: string;
  status?: string;
  lines?: LogLine[];
}

interface TextLog {
  sandbox?: { startedAt?: number | null } | null;
  steps?: LogStep[];
}

/** Plain-text export of a log, matching the download contract. */
export function logText(
  log?: TextLog | null,
  startedAt: number | null = log?.sandbox?.startedAt ?? null,
): string {
  const stamp = (line: LogLine) => {
    if (line.ts) {
      const parsed = Date.parse(line.ts);
      if (Number.isFinite(parsed)) return new Date(parsed).toISOString();
    }
    if (startedAt != null && line.t != null) {
      return new Date(startedAt + line.t).toISOString();
    }
    return "";
  };
  return (log?.steps || [])
    .flatMap((step) => [
      `## ${step.label} (${step.status})`,
      ...(step.lines || []).map((line) => {
        const ts = stamp(line);
        const level = String(line.level || "info")
          .toUpperCase()
          .padEnd(5);
        const source = line.source || "system";
        const body = `${level} [${source}] ${line.text || ""}`;
        return ts ? `${ts} ${body}` : body;
      }),
    ])
    .join("\n");
}

/** Trigger a client-side UTF-8 plain-text file download and defer URL cleanup. */
export function triggerTextDownload(text: string, filename: string): void {
  const blob = new Blob([text], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
