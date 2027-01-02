// Parse and extract offloaded ObserveMedia reference tokens
// (`@@@fi-media:<uuid>:<mime>:<bytes>@@@`) produced by tracer/utils/media_offload.py.

const MEDIA_REF_BODY =
  "@@@fi-media:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}):([A-Za-z0-9.+-]+\\/[A-Za-z0-9.+-]+):(\\d+)@@@";

const MEDIA_REF_EXACT = new RegExp(`^${MEDIA_REF_BODY}$`);
const MEDIA_REF_ANYWHERE = new RegExp(MEDIA_REF_BODY, "g");
// Match markdown image syntax wrapping a token `![alt](@@@fi-media:...@@@)`
// (with optional title) or a bare token outside code blocks. Lengths are
// bounded to prevent quadratic backtracking on adversarial inputs.
const MEDIA_REF_OR_MD_IMAGE = new RegExp(
  `!\\[[^\\]\\n]{0,200}\\]\\((${MEDIA_REF_BODY})(?:\\s+"[^"\\n]{0,200}")?\\)|(${MEDIA_REF_BODY})`,
  "g",
);

const FENCE_OPEN_RE = /^( {0,3}(?:> ?)*)(`{3,}|~{3,})/;
const MAX_JSON_PARSE_LEN = 200_000;
export const DEFAULT_MEDIA_LIMIT = 20;

const MEDIA_PART_TYPES = new Set([
  "image",
  "image_url",
  "input_image",
  "output_image",
  "audio",
  "audio_url",
  "input_audio",
  "output_audio",
  "video",
  "video_url",
  "input_video",
  "output_video",
]);

const MEDIA_MODALITIES = new Set(["image", "audio", "video"]);

const UNTYPED_MEDIA_PART_KEYS = new Set([
  "image",
  "image.url",
  "image.image.url",
  "image_url",
  "image_url.url",
  "audio",
  "audio.url",
  "audio_content.url",
  "input_audio",
  "video",
  "video.url",
  "mime_type",
  "mimeType",
  "media_type",
  "detail",
  "format",
]);

// Read own data properties only so untrusted telemetry getters never execute.
const own = (value, key) =>
  value && typeof value === "object"
    ? Object.getOwnPropertyDescriptor(value, key)?.value
    : undefined;

/** `{id, mimeType, sizeBytes}` of an exact offloaded-media token, else null. */
export function parseMediaRef(value) {
  const match =
    typeof value === "string" ? MEDIA_REF_EXACT.exec(value.trim()) : null;
  return match
    ? { id: match[1], mimeType: match[2], sizeBytes: Number(match[3]) }
    : null;
}

/** True when a string contains at least one valid offloaded-media token. */
export function containsMediaRef(value) {
  if (typeof value !== "string" || !value.includes("@@@fi-media:")) {
    return false;
  }
  MEDIA_REF_ANYWHERE.lastIndex = 0;
  return MEDIA_REF_ANYWHERE.test(value);
}

/** Unique offloaded-media tokens in `value`, in first-seen order. */
export function extractMediaRefs(value) {
  if (typeof value !== "string" || !value.includes("@@@fi-media:")) {
    return [];
  }
  const seen = new Set();
  const tokens = [];
  MEDIA_REF_ANYWHERE.lastIndex = 0;
  let match = MEDIA_REF_ANYWHERE.exec(value);
  while (match !== null) {
    const token = match[0];
    if (!seen.has(token)) {
      seen.add(token);
      tokens.push(token);
    }
    match = MEDIA_REF_ANYWHERE.exec(value);
  }
  return tokens;
}

/** Replace internal `@@@fi-media:...@@@` tokens with compact labels for previews/cells. */
export function formatMediaRefsForSummary(value) {
  if (typeof value !== "string" || !value.includes("@@@fi-media:")) {
    return value;
  }
  MEDIA_REF_ANYWHERE.lastIndex = 0;
  return value.replace(MEDIA_REF_ANYWHERE, (_match, _id, mimeType) => {
    if (mimeType.startsWith("image/")) return "[Image]";
    if (mimeType.startsWith("audio/")) return "[Audio]";
    if (mimeType.startsWith("video/")) return "[Video]";
    return "[Media]";
  });
}

/** Split markdown into fenced code blocks and prose chunks so fences never break. */
function splitByCodeFences(text) {
  const lines = text.split("\n");
  const blocks = [];
  let buffer = [];
  let fenceChar = null;
  let fenceLen = 0;
  let fenceQuoted = false;

  const flush = (fenced) => {
    if (buffer.length > 0) {
      blocks.push({ fenced, text: buffer.join("\n") });
      buffer = [];
    }
  };

  for (const line of lines) {
    if (!fenceChar) {
      const open = FENCE_OPEN_RE.exec(line);
      if (open) {
        flush(false);
        fenceQuoted = open[1].includes(">");
        fenceChar = open[2][0];
        fenceLen = open[2].length;
        buffer.push(line);
      } else {
        buffer.push(line);
      }
    } else {
      buffer.push(line);
      const trimmed = fenceQuoted
        ? line.replace(/^ {0,3}(?:> ?)*/, "")
        : line.replace(/^ {0,3}/, "");
      let count = 0;
      while (count < trimmed.length && trimmed[count] === fenceChar) {
        count += 1;
      }
      if (count >= fenceLen && trimmed.slice(count).trim() === "") {
        flush(true);
        fenceChar = null;
        fenceLen = 0;
        fenceQuoted = false;
      }
    }
  }
  flush(Boolean(fenceChar));
  return blocks;
}

/** Find `[start, end)` bounds of inline backtick code spans in O(n) time, stopping at blank lines. */
function findInlineCodeRanges(text) {
  const ranges = [];
  const blankLineRe = /\n[ \t]*\n/g;
  let paraStart = 0;

  const scanParagraph = (startOffset, endOffset) => {
    const runs = [];
    const byLen = new Map();
    let i = startOffset;
    while (i < endOffset) {
      if (text[i] !== "`") {
        i += 1;
        continue;
      }
      const runStart = i;
      while (i < endOffset && text[i] === "`") {
        i += 1;
      }
      const len = i - runStart;
      const runIdx = runs.length;
      runs.push({ start: runStart, end: i, len });
      const list = byLen.get(len);
      if (list) list.push(runIdx);
      else byLen.set(len, [runIdx]);
    }
    const cursors = new Map();
    let idx = 0;
    while (idx < runs.length) {
      const { start, len } = runs[idx];
      const list = byLen.get(len);
      let pos = cursors.get(len) ?? 0;
      while (pos < list.length && list[pos] <= idx) {
        pos += 1;
      }
      cursors.set(len, pos);
      if (pos < list.length) {
        const closeIdx = list[pos];
        ranges.push([start, runs[closeIdx].end]);
        idx = closeIdx + 1;
      } else {
        idx += 1;
      }
    }
  };

  let sep = blankLineRe.exec(text);
  while (sep !== null) {
    scanParagraph(paraStart, sep.index);
    paraStart = sep.index + sep[0].length;
    sep = blankLineRe.exec(text);
  }
  scanParagraph(paraStart, text.length);
  return ranges;
}

/**
 * Split text into markdown text segments, inline media segments, and intact
 * fenced code blocks (with any tokens referenced inside code attached).
 */
export function splitMediaRefSegments(text) {
  if (typeof text !== "string" || !text) return [];
  if (!containsMediaRef(text)) {
    return [{ type: "text", text }];
  }

  const segments = [];
  const pushText = (chunk) => {
    if (!chunk.trim()) return;
    const inlineTokens = extractMediaRefs(chunk);
    segments.push(
      inlineTokens.length > 0
        ? { type: "text", text: chunk, tokens: inlineTokens }
        : { type: "text", text: chunk },
    );
  };

  for (const block of splitByCodeFences(text)) {
    if (block.fenced) {
      segments.push({
        type: "fenced",
        text: block.text,
        tokens: extractMediaRefs(block.text),
      });
      continue;
    }

    const codeRanges = block.text.includes("`")
      ? findInlineCodeRanges(block.text)
      : [];
    let rangeIdx = 0;
    const insideCode = (pos) => {
      while (rangeIdx < codeRanges.length && codeRanges[rangeIdx][1] <= pos) {
        rangeIdx += 1;
      }
      return (
        rangeIdx < codeRanges.length &&
        pos >= codeRanges[rangeIdx][0] &&
        pos < codeRanges[rangeIdx][1]
      );
    };

    MEDIA_REF_OR_MD_IMAGE.lastIndex = 0;
    let cursor = 0;
    let match = MEDIA_REF_OR_MD_IMAGE.exec(block.text);
    while (match !== null) {
      if (insideCode(match.index)) {
        match = MEDIA_REF_OR_MD_IMAGE.exec(block.text);
        continue;
      }
      if (match.index > cursor) {
        pushText(block.text.slice(cursor, match.index));
      }
      const token = match[1] || match[5];
      if (token) {
        segments.push({ type: "media", token });
      }
      cursor = match.index + match[0].length;
      match = MEDIA_REF_OR_MD_IMAGE.exec(block.text);
    }
    if (cursor < block.text.length) {
      pushText(block.text.slice(cursor));
    }
  }
  return segments;
}

/** Parse a JSON object/array string for intact display, preserving long numeric IDs. */
export function tryParseJsonContainer(text) {
  if (typeof text !== "string") return null;
  const trimmed = text.trim();
  if (
    trimmed.length === 0 ||
    trimmed.length > MAX_JSON_PARSE_LEN ||
    (trimmed[0] !== "{" && trimmed[0] !== "[")
  ) {
    return null;
  }
  try {
    const parsed = JSON.parse(trimmed);
    if (parsed && typeof parsed === "object") {
      // JSON.parse rounds numbers with >15 significant digits; keep raw text when present.
      const formatted = /\d[\d.]{15}/.test(trimmed)
        ? trimmed
        : JSON.stringify(parsed, null, 2);
      return { parsed, formatted };
    }
  } catch {
    // Not valid JSON
  }
  return null;
}

/** Count media references that MediaAwareMarkdown will render for `text`. */
export function countRenderedMediaRefs(text) {
  if (typeof text !== "string" || !containsMediaRef(text)) return 0;
  if (tryParseJsonContainer(text)) {
    return extractMediaRefs(text).length;
  }
  return splitMediaRefSegments(text).reduce((total, segment) => {
    if (segment.type === "media") return total + 1;
    return total + (segment.tokens ? segment.tokens.length : 0);
  }, 0);
}

function asMediaToken(candidate) {
  if (typeof candidate !== "string") return "";
  return parseMediaRef(candidate) ? candidate.trim() : "";
}

function readTokenField(candidate) {
  const direct = asMediaToken(candidate);
  if (direct) return direct;
  if (!candidate || typeof candidate !== "object") return "";
  return (
    asMediaToken(own(candidate, "url")) ||
    asMediaToken(own(candidate, "data")) ||
    asMediaToken(own(candidate, "uri"))
  );
}

/**
 * Extract an exact `@@@fi-media:...@@@` token from a structured multimodal
 * message content part (OpenAI, OpenInference/FI, Anthropic, Gemini, or
 * native OTel GenAI blob/uri). Returns "" for non-media parts or non-tokens.
 */
export function extractPartMediaRef(part) {
  if (!part || typeof part !== "object" || Array.isArray(part)) return "";

  const type = own(part, "type");
  const lowerType = typeof type === "string" ? type.toLowerCase() : "";

  const inlineData = own(part, "inlineData") ?? own(part, "inline_data");
  if (inlineData && typeof inlineData === "object") {
    const token = asMediaToken(own(inlineData, "data"));
    if (token) return token;
  }

  const inputAudio = own(part, "input_audio");
  if (inputAudio && typeof inputAudio === "object") {
    const token = readTokenField(inputAudio);
    if (token) return token;
  }

  const source = own(part, "source");
  if (MEDIA_PART_TYPES.has(lowerType) && source && typeof source === "object") {
    const token = readTokenField(source);
    if (token) return token;
  }

  const modality = own(part, "modality");
  if (
    typeof modality === "string" &&
    MEDIA_MODALITIES.has(modality.toLowerCase()) &&
    (lowerType === "blob" || lowerType === "uri")
  ) {
    const candidate =
      lowerType === "blob" ? own(part, "content") : own(part, "uri");
    const token = asMediaToken(candidate);
    if (token) return token;
  }

  const isTypedMedia = MEDIA_PART_TYPES.has(lowerType);
  const keys = Object.keys(part);
  const isUntypedMedia =
    !lowerType &&
    keys.length > 0 &&
    keys.every((key) => UNTYPED_MEDIA_PART_KEYS.has(key));

  if (!isTypedMedia && !isUntypedMedia) return "";

  const imageField = own(part, "image");
  const explicitToken =
    readTokenField(imageField) ||
    readTokenField(own(imageField, "image")) ||
    readTokenField(own(part, "image.url")) ||
    readTokenField(own(part, "image.image.url")) ||
    readTokenField(own(part, "image_url")) ||
    readTokenField(own(part, "image_url.url")) ||
    readTokenField(own(part, "audio")) ||
    readTokenField(own(part, "audio.url")) ||
    readTokenField(own(part, "audio_content.url")) ||
    readTokenField(own(part, "video")) ||
    readTokenField(own(part, "video.url"));
  if (explicitToken) return explicitToken;

  if (isTypedMedia) {
    return (
      readTokenField(own(part, "url")) ||
      readTokenField(own(part, "uri")) ||
      readTokenField(own(part, "data")) ||
      asMediaToken(own(part, "content"))
    );
  }

  return "";
}
