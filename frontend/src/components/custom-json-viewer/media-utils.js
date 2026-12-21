import { isAudioUrlString } from "src/components/inline-audio/audio-detection";

const SAFE_PROTOCOLS = new Set(["https:", "http:"]);

/**
 * Sanitize a media src value before passing it to an <img> or <audio> tag.
 * Only explicit http(s) URLs, blob URLs, and safe raster image / audio data URIs
 * are permitted; everything else returns an empty string.
 */
export function sanitizeSrc(url) {
  if (typeof url !== "string") return "";
  const trimmed = url.trim();
  if (!trimmed) return "";

  const lower = trimmed.toLowerCase();

  if (lower.startsWith("data:")) {
    if (lower.startsWith("data:image/svg")) return "";
    if (lower.startsWith("data:image/") || lower.startsWith("data:audio/")) {
      return trimmed;
    }
    return "";
  }

  if (lower.startsWith("blob:")) {
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol === "blob:") return trimmed;
    } catch {
      return "";
    }
    return "";
  }

  if (lower.startsWith("http://") || lower.startsWith("https://")) {
    try {
      const parsed = new URL(trimmed);
      if (SAFE_PROTOCOLS.has(parsed.protocol)) return trimmed;
    } catch {
      return "";
    }
  }

  return "";
}

/**
 * Returns true when `value` looks like a previewable image — either a safe
 * raster data:image URI or an http(s)/blob URL ending with a common image
 * extension.
 */
export function isImageValue(value) {
  if (typeof value !== "string") return false;
  const trimmed = value.trim();
  if (!trimmed) return false;
  const lower = trimmed.toLowerCase();
  if (lower.startsWith("data:image/")) {
    return !lower.startsWith("data:image/svg");
  }
  if (!/^https?:\/\//.test(lower) && !lower.startsWith("blob:")) {
    return false;
  }
  const withoutQueryOrFragment = lower.split("?")[0].split("#")[0];
  return /\.(png|jpe?g|gif|webp|bmp|avif|ico)$/.test(withoutQueryOrFragment);
}

/**
 * Returns true when `value` looks like audio — reuses the shared
 * audio-detection helper.
 */
export function isAudioValue(value) {
  return isAudioUrlString(value);
}
