// Reads the peaks pyramid the media worker writes: level, then channel, then
// bucket, each bucket a signed little-endian 16-bit (low, high) pair.
export const MAX_PEAK_BYTES = 32768;

const isInteger = Number.isSafeInteger;

const invalid = () => new Error("Invalid peaks");

// Validates the `X-Attachment-Peaks` header against the advertised byte
// length and returns the parsed descriptor. Anything off is refused.
export function peakDescriptor(header, length) {
  if (
    !header ||
    header.length > 1024 ||
    !isInteger(length) ||
    length < 4 ||
    length > MAX_PEAK_BYTES
  )
    throw invalid();
  const descriptor = JSON.parse(header);
  const {
    sample_rate: rate,
    channels,
    frame_count: frames,
    levels,
  } = descriptor;
  if (
    descriptor.v !== 1 ||
    !isInteger(rate) ||
    rate < 8000 ||
    rate > 96000 ||
    ![1, 2].includes(channels) ||
    !isInteger(frames) ||
    frames < 1 ||
    frames > rate * 30 ||
    !Array.isArray(levels) ||
    levels.length !== 3
  )
    throw invalid();
  // Level i holds buckets of (rate / 100, rounded down) * 10^i frames: 10 ms,
  // 100 ms and 1 s.
  let size = 0;
  for (const [i, level] of levels.entries()) {
    if (
      level.frames_per_bucket !== Math.floor(rate / 100) * 10 ** i ||
      level.buckets !== Math.ceil(frames / level.frames_per_bucket)
    )
      throw invalid();
    size += 4 * channels * level.buckets;
  }
  if (size !== length) throw invalid();
  return descriptor;
}

// Decodes every level for validation, but keeps only the finest one, with
// all channels merged into one (min low, max high) pair per bucket.
export function decodePeaks(descriptor, bytes) {
  const view = new DataView(bytes);
  let offset = 0;
  const pairs = [];
  for (const [i, level] of descriptor.levels.entries())
    for (let channel = 0; channel < descriptor.channels; channel++)
      for (let bucket = 0; bucket < level.buckets; bucket++) {
        const low = view.getInt16(offset, true);
        const high = view.getInt16(offset + 2, true);
        offset += 4;
        if (low > high) throw invalid();
        if (i === 0) {
          const seen = pairs[bucket];
          pairs[bucket] = seen
            ? [Math.min(seen[0], low), Math.max(seen[1], high)]
            : [low, high];
        }
      }
  if (offset !== bytes.byteLength) throw invalid();
  return {
    pairs,
    frames: descriptor.frame_count,
    width: descriptor.levels[0].frames_per_bucket,
  };
}

// Lays decoded peaks onto `pixels` columns of the recording timeline. A
// column no segment covers (a gap) stays null; where segments overlap
// (separate tracks) the column keeps the widest pair. A standalone file
// listed as several segments of one occurrence is drawn once, across the
// whole duration.
export function peakOverview(manifest, byId, pixels = 512) {
  const bars = Array(pixels).fill(null);
  const segments = manifest.segments;
  const parts =
    segments.every((s) => s.occurrence_id === segments[0].occurrence_id) &&
    segments.length > 1
      ? [{ ...segments[0], start_ms: 0, duration_ms: manifest.duration_ms }]
      : segments;
  for (const segment of parts) {
    const { pairs, width, frames } = byId.get(segment.occurrence_id);
    const column = (frame) =>
      ((segment.start_ms + (segment.duration_ms * frame) / frames) * pixels) /
      manifest.duration_ms;
    pairs.forEach(([low, high], i) => {
      const end = Math.min(
        pixels,
        Math.ceil(column(Math.min((i + 1) * width, frames))),
      );
      for (let x = Math.max(0, Math.floor(column(i * width))); x < end; x++) {
        const old = bars[x];
        bars[x] = old
          ? [Math.min(old[0], low), Math.max(old[1], high)]
          : [low, high];
      }
    });
  }
  return bars;
}
