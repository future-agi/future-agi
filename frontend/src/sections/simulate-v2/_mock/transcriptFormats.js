/*
  Upload transcript or file — the formats and limits of the real panel
  (feat/TH-10711-imports-in-drawer, UploadPanel.tsx / evidence.constants.js),
  so the prototype reads the same.
*/

export const MAX_TRANSCRIPTS = 20;
export const MAX_TRANSCRIPT_CHARS = 500000;
export const MAX_IMPORT_KEPT_CHARS = 60000;
export const TRANSCRIPT_NAME_CHARS = 120;

export const TRANSCRIPT_FORMATS = {
  json: "JSON messages",
  text: "User: / Agent: lines",
  csv: "CSV with role and text",
};

/** The format a transcript is in, from its file name or its first line. */
export const guessFormat = (name, text) => {
  const extension = /\.([a-z]+)$/i.exec(name ?? "")?.[1]?.toLowerCase();
  if (extension === "json") return "json";
  if (extension === "csv") return "csv";
  if (extension === "txt") return "text";
  const start = (text ?? "").trimStart();
  if (start.startsWith("[") || start.startsWith("{")) return "json";
  const header = start.split(/\r?\n/, 1)[0].toLowerCase();
  if (header.includes(",") && /\b(role|speaker)\b/.test(header)) return "csv";
  return "text";
};

const CALLER = /^(user|customer|caller|client|human)$/i;
const lineOf = (role, text) =>
  `${CALLER.test(String(role).trim()) ? "Customer" : "Agent"}: ${String(text ?? "").trim()}`;

/** Any of the three formats as "Customer: … / Agent: …" lines. */
export const transcriptLinesOf = (format, text) => {
  const raw = String(text || "");
  if (format === "json") {
    try {
      const j = JSON.parse(raw);
      const msgs = Array.isArray(j) ? j : j.messages || j.turns || [];
      return msgs
        .map((m) => lineOf(m.role || m.speaker, m.content ?? m.text))
        .join("\n");
    } catch {
      return "";
    }
  }
  if (format === "csv") {
    const [head, ...rows] = raw.split(/\r?\n/).filter(Boolean);
    const cols = (head || "").split(",").map((c) => c.trim().toLowerCase());
    const r = cols.findIndex((c) => c === "role" || c === "speaker");
    const t = cols.findIndex((c) => ["text", "content", "message"].includes(c));
    if (r < 0 || t < 0) return "";
    return rows
      .map((l) => {
        const cells = l.split(",");
        return lineOf(cells[r], cells.slice(t).join(","));
      })
      .join("\n");
  }
  return raw;
};

/** The rows of an uploaded CSV or JSON file, as objects. */
export const rowsOfFile = (text) => {
  const raw = String(text || "").trim();
  if (raw.startsWith("[") || raw.startsWith("{")) {
    try {
      const j = JSON.parse(raw);
      return (Array.isArray(j) ? j : j.rows || []).filter(
        (r) => r && typeof r === "object",
      );
    } catch {
      return [];
    }
  }
  const [head, ...lines] = raw.split(/\r?\n/).filter(Boolean);
  const cols = (head || "").split(",").map((c) => c.trim());
  return lines.map((l) => {
    const cells = l.split(",");
    return Object.fromEntries(cols.map((c, i) => [c, (cells[i] || "").trim()]));
  });
};

const PROMPT =
  /^(prompt|input|question|message|request|user|customer_message)$/i;
const EXPECTED = /^(expected|expected_outcome|outcome|resolution|answer)$/i;

/**
 * A CSV or JSON of rows becomes a dataset named after the file, so it can be
 * reused — the dataset panel then opens on it. Null when no column holds the
 * caller's request.
 */
export const datasetFromFile = (name, rows) => {
  const keys = [...new Set(rows.flatMap((r) => Object.keys(r)))];
  if (!rows.length || !keys.some((k) => PROMPT.test(k))) return null;
  const columns = keys.map((key) => {
    const samples = rows.map((r) => String(r[key] ?? ""));
    return {
      key,
      label: key,
      type: "text",
      role: PROMPT.test(key)
        ? "prompt"
        : EXPECTED.test(key)
          ? "expected"
          : "context",
      samples,
      sample: samples[0],
    };
  });
  return {
    id: `ds-up-${Date.now().toString(36)}`,
    name,
    description: "Uploaded file",
    rowCount: rows.length,
    updated: "just now",
    source: "Uploaded",
    columns,
  };
};
