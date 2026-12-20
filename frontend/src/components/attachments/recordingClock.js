import { formatClock } from "../VoiceDetailDrawerV2/transcriptUtils";

// A recording shorter than one second also shows tenths, so its clock moves.
export const recordingClock = (value, duration) =>
  duration < 1
    ? `${formatClock(value)}.${Math.floor(value * 10 + 1e-6) % 10}`
    : formatClock(value);
