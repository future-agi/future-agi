// Match flat OTel media attribute paths. Source of truth:
// `MessageContentAttributes` in core-backend/futureagi/tracer/utils/otel.py.

import { sanitizeMediaSrc } from "src/components/custom-json-viewer/media-utils";

const SAFE_RASTER_IMAGE_MIMES = new Set([
  "image/png",
  "image/jpeg",
  "image/jpg",
  "image/gif",
  "image/webp",
  "image/avif",
  "image/bmp",
  "image/x-icon",
]);

const RAW_BASE64_RE = /^[A-Za-z0-9+/]{8,}={0,2}$/;
// Base64 characters whose low 2 bits equal 01 (high 2 bits of ASCII 'W' = 0x57).
const WEBP_CHAR10_BITS = "BFJNRVZdhlptx159";

const IMAGE_PART_TYPES = new Set([
  "image",
  "image_url",
  "input_image",
  "output_image",
]);

const UNTYPED_IMAGE_PART_KEYS = new Set([
  "image",
  "image.url",
  "image.image.url",
  "image_url",
  "image_url.url",
  "mime_type",
  "mimeType",
  "media_type",
  "detail",
]);

const own = (value, key) =>
  value && typeof value === "object"
    ? Object.getOwnPropertyDescriptor(value, key)?.value
    : undefined;

function sniffBase64ImageMime(compact, normalizedHint) {
  if (compact.startsWith("iVBORw0KGgo")) return "image/png";
  if (/^\/9j\/[24567/]/.test(compact)) return "image/jpeg";
  if (compact.startsWith("R0lGODlh") || compact.startsWith("R0lGODdh")) {
    return "image/gif";
  }
  if (
    compact.startsWith("UklGR") &&
    compact.length >= 16 &&
    WEBP_CHAR10_BITS.includes(compact[10]) &&
    compact.slice(11, 16) === "XRUJQ"
  ) {
    return "image/webp";
  }
  if (normalizedHint === "image/bmp" && /^Qk[0-3]/.test(compact)) {
    return "image/bmp";
  }
  if (normalizedHint === "image/x-icon" && compact.startsWith("AAABAA")) {
    return "image/x-icon";
  }
  return "";
}

/**
 * Normalize and sanitize a candidate image src for <img src>.
 * Allows safe raster data:image/* URIs, http(s)/blob URLs, and raw base64
 * raster payloads (PNG/JPEG/GIF/WebP) prefixed with a matching data URI.
 * Rejects relative paths, javascript:, SVG/HTML data URIs, and attachment refs.
 */
export function normalizeImageSrc(value, mimeType) {
  if (typeof value !== "string") return "";
  const trimmed = value.trim();
  if (!trimmed) return "";

  const safe = sanitizeMediaSrc(trimmed, "image");
  if (safe) {
    if (safe.toLowerCase().startsWith("data:")) {
      const comma = safe.indexOf(",");
      if (comma === -1 || !safe.slice(comma + 1).trim()) return "";
    }
    return safe;
  }

  const compact = trimmed.replace(/\s+/g, "");
  if (
    compact.length < 8 ||
    compact.length % 4 !== 0 ||
    !RAW_BASE64_RE.test(compact)
  ) {
    return "";
  }

  const normalizedHint =
    typeof mimeType === "string"
      ? mimeType.trim().toLowerCase().split(";")[0].trim()
      : "";
  if (normalizedHint && !SAFE_RASTER_IMAGE_MIMES.has(normalizedHint)) {
    return "";
  }

  const detectedMime = sniffBase64ImageMime(compact, normalizedHint);
  return detectedMime ? `data:${detectedMime};base64,${compact}` : "";
}

function readUrlCandidate(candidate) {
  if (typeof candidate === "string") return candidate;
  const url = own(candidate, "url");
  return typeof url === "string" ? url : "";
}

/**
 * Extract a safe, renderable image src from a structured message content part
 * (FI/OpenInference message_content, OpenAI image_url, Anthropic source,
 * Gemini inlineData/inline_data, or OTel native GenAI blob/uri).
 * Returns "" for non-image parts, fi-attachment references, or unsafe URLs.
 */
export function extractPartImageSrc(part) {
  if (!part || typeof part !== "object" || Array.isArray(part)) return "";

  const type = own(part, "type");
  const lowerType = typeof type === "string" ? type.toLowerCase() : "";
  const mimeType =
    own(part, "mime_type") ?? own(part, "mimeType") ?? own(part, "media_type");

  const inlineData = own(part, "inlineData") ?? own(part, "inline_data");
  if (inlineData && typeof inlineData === "object") {
    const inlineMime =
      own(inlineData, "mimeType") ?? own(inlineData, "mime_type");
    return normalizeImageSrc(own(inlineData, "data"), inlineMime);
  }

  const source = own(part, "source");
  if (lowerType === "image" && source && typeof source === "object") {
    const sourceMime = own(source, "media_type") ?? own(source, "mime_type");
    const candidate = own(source, "data") ?? own(source, "url");
    const src = normalizeImageSrc(candidate, sourceMime);
    if (src) return src;
  }

  const modality = own(part, "modality");
  if (
    typeof modality === "string" &&
    modality.toLowerCase() === "image" &&
    (lowerType === "blob" || lowerType === "uri")
  ) {
    const candidate =
      lowerType === "blob" ? own(part, "content") : own(part, "uri");
    return normalizeImageSrc(candidate, mimeType);
  }

  const isTypedImage = IMAGE_PART_TYPES.has(lowerType);
  const isUntypedImage =
    !lowerType &&
    Object.keys(part).length > 0 &&
    Object.keys(part).every((key) => UNTYPED_IMAGE_PART_KEYS.has(key));

  if (!isTypedImage && !isUntypedImage) return "";

  const imageField = own(part, "image");
  const explicitImage =
    readUrlCandidate(imageField) ||
    readUrlCandidate(own(imageField, "image")) ||
    readUrlCandidate(own(part, "image.url")) ||
    readUrlCandidate(own(part, "image.image.url")) ||
    readUrlCandidate(own(part, "image_url")) ||
    readUrlCandidate(own(part, "image_url.url"));
  if (explicitImage) {
    return normalizeImageSrc(explicitImage, mimeType);
  }

  if (isTypedImage) {
    const fallback =
      readUrlCandidate(own(part, "url")) || readUrlCandidate(own(part, "data"));
    if (fallback) return normalizeImageSrc(fallback, mimeType);
  }

  return "";
}

export function isImageAttrPath(path) {
  if (typeof path !== "string") return false;
  return /\.(image|image\.url|image_url\.url)$/i.test(path);
}

export function isAudioAttrPath(path) {
  if (typeof path !== "string") return false;
  return /\.(audio|audio_content\.url)$/i.test(path);
}
