import { isAudioUrlString } from "src/components/inline-audio/audio-detection";

const SAFE_IMAGE_DATA_PREFIXES = [
  "data:image/png;",
  "data:image/jpeg;",
  "data:image/jpg;",
  "data:image/gif;",
  "data:image/webp;",
  "data:image/avif;",
  "data:image/bmp;",
  "data:image/x-icon;",
];

const SAFE_AUDIO_DATA_PREFIXES = [
  "data:audio/mpeg;",
  "data:audio/mp3;",
  "data:audio/wav;",
  "data:audio/x-wav;",
  "data:audio/ogg;",
  "data:audio/webm;",
  "data:audio/aac;",
  "data:audio/flac;",
  "data:audio/mp4;",
  "data:audio/m4a;",
];

const SAFE_REMOTE_PROTOCOLS = new Set(["https:", "http:"]);
const IMAGE_EXTENSION_RE = /\.(png|jpe?g|gif|webp|avif|bmp|ico)$/i;

/**
 * Validate and sanitize a media src value before rendering into <img>/<audio>.
 * Rejects javascript:, data:text/html, data:image/svg+xml, relative paths, and
 * malformed URLs.
 */
export function sanitizeMediaSrc(url, kind) {
  if (typeof url !== "string") return "";
  const trimmed = url.trim();
  if (!trimmed) return "";

  const lower = trimmed.toLowerCase();

  if (kind !== "audio") {
    for (const prefix of SAFE_IMAGE_DATA_PREFIXES) {
      if (lower.startsWith(prefix)) return trimmed;
    }
  }
  if (kind !== "image") {
    for (const prefix of SAFE_AUDIO_DATA_PREFIXES) {
      if (lower.startsWith(prefix)) return trimmed;
    }
  }

  try {
    const parsed = new URL(trimmed);
    if (SAFE_REMOTE_PROTOCOLS.has(parsed.protocol) || parsed.protocol === "blob:") {
      return trimmed;
    }
  } catch {
    // Reject unparseable or relative URLs.
  }

  return "";
}

/**
 * True when a sanitized media URL points to a remote http(s) origin.
 * Remote URLs stay collapsed behind an explicit click-to-preview control so
 * rendering JSON never triggers automatic third-party network requests.
 */
export function isRemoteMediaUrl(url) {
  if (typeof url !== "string") return false;
  try {
    const parsed = new URL(url.trim());
    return SAFE_REMOTE_PROTOCOLS.has(parsed.protocol);
  } catch {
    return false;
  }
}

export function isImageValue(value) {
  const safe = sanitizeMediaSrc(value, "image");
  if (!safe) return false;
  const lower = safe.toLowerCase();
  if (lower.startsWith("data:image/")) return true;
  try {
    const parsed = new URL(safe);
    return (
      SAFE_REMOTE_PROTOCOLS.has(parsed.protocol) &&
      IMAGE_EXTENSION_RE.test(parsed.pathname)
    );
  } catch {
    return false;
  }
}

export function isAudioValue(value) {
  const safe = sanitizeMediaSrc(value, "audio");
  if (!safe) return false;
  return isAudioUrlString(safe);
}
