const SAFE_IMAGE_DATA_PREFIXES = [
  "data:image/png;base64,",
  "data:image/jpeg;base64,",
  "data:image/webp;base64,",
];

const SAFE_AUDIO_DATA_PREFIXES = [
  "data:audio/wav;base64,",
  "data:audio/mpeg;base64,",
  "data:audio/mp3;base64,",
  "data:audio/ogg;base64,",
];

export const HELD_OUT_SPLIT_NOTICE =
  "Held-out test split — ground-truth reference is hidden";

export const MATERIALIZATION_TYPE_LABELS = Object.freeze({
  document: "Document",
  utterance: "Utterance",
  visual: "Visual",
  procedural_task: "Procedural task",
});

function isPlainRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function hasUnsafeUrlChars(value) {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f || code === 0x5c) return true;
  }
  return false;
}

export function isSafeScenarioMediaUrl(url, mediaKind = "") {
  if (typeof url !== "string") return false;
  const trimmed = url.trim();
  if (!trimmed || hasUnsafeUrlChars(trimmed)) return false;
  if (trimmed.startsWith("/")) {
    return (
      trimmed.length > 1 &&
      trimmed.charCodeAt(1) > 0x20 &&
      trimmed[1] !== "/" &&
      trimmed[1] !== "\\"
    );
  }
  if (trimmed.startsWith("https://") || trimmed.startsWith("http://")) {
    return true;
  }
  const normalizedKind = String(mediaKind || "")
    .trim()
    .toLowerCase();
  if (normalizedKind === "audio") {
    return SAFE_AUDIO_DATA_PREFIXES.some((prefix) =>
      trimmed.startsWith(prefix),
    );
  }
  return SAFE_IMAGE_DATA_PREFIXES.some((prefix) => trimmed.startsWith(prefix));
}

export function getScenarioMedia(row) {
  if (!row || typeof row !== "object") {
    return { url: null, kind: "" };
  }
  const rawUrl =
    row.mediaPreviewUrl ??
    row.media_preview_url ??
    row._raw?.media_preview_url ??
    null;
  const rawKind =
    row.mediaKind ?? row.media_kind ?? row._raw?.media_kind ?? "";
  const kind =
    typeof rawKind === "string" ? rawKind.trim().toLowerCase() : "";
  const url = isSafeScenarioMediaUrl(rawUrl, kind) ? rawUrl.trim() : null;
  if (!url || (kind !== "image" && kind !== "audio")) {
    return { url: null, kind: "" };
  }
  return { url, kind };
}

export function getScenarioSplit(row) {
  if (!row || typeof row !== "object") return "";
  const rawSplit = row.split ?? row._raw?.split ?? "";
  return typeof rawSplit === "string" ? rawSplit.trim().toLowerCase() : "";
}

export function isHeldOutTestSplit(row) {
  const split = getScenarioSplit(row);
  return split === "test" || split === "blind" || split === "held_out";
}

export function getScenarioMaterialization(row) {
  if (!row || typeof row !== "object") return null;
  const raw =
    row.materializationSpec ??
    row.materialization_spec ??
    row._raw?.materialization_spec ??
    null;
  return isPlainRecord(raw) ? raw : null;
}

export function formatMutationChip(entry, options = {}) {
  if (typeof entry === "string") {
    return entry.trim();
  }
  if (!isPlainRecord(entry)) {
    return "";
  }
  const op = String(
    entry.op ?? entry.name ?? entry.kind ?? entry.type ?? "",
  ).trim();
  if (!op) return "";

  const isHeldOut =
    Boolean(options?.heldOut) ||
    isHeldOutTestSplit({ split: options?.split });
  if (isHeldOut) {
    return op;
  }

  const qualifierRaw =
    entry.text ??
    entry.profile ??
    entry.target_field ??
    entry.label ??
    entry.mode;
  if (
    (typeof qualifierRaw === "string" && qualifierRaw.trim()) ||
    (typeof qualifierRaw === "number" && Number.isFinite(qualifierRaw))
  ) {
    const qualifier = String(qualifierRaw).trim();
    if (qualifier && qualifier !== op) {
      return `${op}: ${qualifier}`;
    }
  }
  return op;
}

export function extractMutationChips(materializationSpec, options = {}) {
  if (!isPlainRecord(materializationSpec)) return [];
  const spec = isPlainRecord(materializationSpec.spec)
    ? materializationSpec.spec
    : materializationSpec;

  const rawLists = [
    spec.mutations,
    spec.perturbations,
    spec.acoustic_mutations,
    spec.visual_mutations,
  ];

  const seen = new Set();
  const chips = [];
  const addChip = (label) => {
    const clean = String(label || "").trim();
    if (!clean || seen.has(clean)) return;
    seen.add(clean);
    chips.push(clean);
  };

  for (const list of rawLists) {
    if (!Array.isArray(list)) continue;
    for (const item of list) {
      addChip(formatMutationChip(item, options));
    }
  }

  const perturbProfile =
    typeof spec.perturb_profile === "string"
      ? spec.perturb_profile.trim()
      : "";
  if (perturbProfile && perturbProfile.toLowerCase() !== "clean") {
    addChip(perturbProfile);
  }

  return chips;
}

export function getMaterializationSummary(materializationSpec, options = {}) {
  if (!isPlainRecord(materializationSpec)) return null;
  const type =
    typeof materializationSpec.type === "string"
      ? materializationSpec.type.trim().toLowerCase()
      : "";
  const spec = isPlainRecord(materializationSpec.spec)
    ? materializationSpec.spec
    : {};
  const family =
    typeof spec.family === "string" ? spec.family.trim() : "";
  const domain =
    typeof spec.domain === "string" ? spec.domain.trim() : "";
  const languages = Array.isArray(spec.languages)
    ? spec.languages.map((lang) => String(lang || "").trim()).filter(Boolean)
    : typeof spec.language === "string" && spec.language.trim()
      ? [spec.language.trim()]
      : [];
  const mutations = extractMutationChips(materializationSpec, options);

  if (
    !type &&
    !family &&
    !domain &&
    languages.length === 0 &&
    mutations.length === 0
  ) {
    return null;
  }

  return {
    type,
    typeLabel: MATERIALIZATION_TYPE_LABELS[type] || type || "Materialized",
    family,
    domain,
    languages,
    mutations,
  };
}
