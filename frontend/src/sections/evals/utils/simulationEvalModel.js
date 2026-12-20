const AUDIO_FIELD_KEYS = new Set([
  "audio_url",
  "recording_url",
  "stereo_recording_url",
  "call.voice_recording",
  "call.stereo_recording",
  "call.assistant_recording",
  "call.customer_recording",
  "call.recording_url",
  "call.stereo_recording_url",
]);

const AUDIO_URL_PATTERN =
  /\.(?:wav|mp3|m4a|ogg|oga|flac|aac|opus|webm)(?:[?#]|$)/i;

const NON_AUDIO_TURING_MODELS = new Set(["turing_flash", "turing_small"]);

/**
 * Route audio-input simulation evaluations to Turing Large when Turing Flash
 * or Turing Small is selected, while leaving text-only and non-Turing models
 * unchanged.
 */
export function resolveSimulationEvalModel(
  model,
  evalMapping = {},
  selections = {},
) {
  if (!NON_AUDIO_TURING_MODELS.has(model)) {
    return model;
  }
  const hasAudioField = Object.values(selections || {}).some((sel) =>
    AUDIO_FIELD_KEYS.has(sel?.field),
  );
  const hasAudioValue = Object.entries(evalMapping || {}).some(
    ([key, value]) => {
      if (typeof value !== "string" || !value.trim()) return false;
      const trimmed = value.trim();
      if (/^data:audio\//i.test(trimmed)) return true;
      if (AUDIO_FIELD_KEYS.has(key) && /^https?:\/\//i.test(trimmed)) {
        return true;
      }
      return /^https?:\/\//i.test(trimmed) && AUDIO_URL_PATTERN.test(trimmed);
    },
  );
  return hasAudioField || hasAudioValue ? "turing_large" : model;
}
