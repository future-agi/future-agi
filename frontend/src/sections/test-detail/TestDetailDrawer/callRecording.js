import { normalizeRecordings } from "src/utils/utils";

const anyUrl = (r) =>
  Boolean(r.stereo || r.combined || r.assistant || r.customer);

// Whether AudioPlayerCustom has audio to play for this call.
export const hasCallRecording = (data) => {
  if (data?.module === "project") {
    return (
      Boolean(data?.recording_available) &&
      anyUrl(normalizeRecordings(data?.recording))
    );
  }
  if (data?.audio_url ?? data?.audioUrl) return true;
  return anyUrl(normalizeRecordings(data?.recordings));
};
