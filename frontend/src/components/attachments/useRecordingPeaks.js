import { useEffect, useState } from "react";
import { resolveAttachments } from "./client";
import { peakDescriptor, decodePeaks, peakOverview } from "./recordingPeaks";

// Reads one authorized peaks derivative from the media gateway. The response
// has to be exactly what the gateway serves, and the body may never grow past
// the advertised length.
async function readPeaks(path, signal) {
  const response = await fetch(path, {
    credentials: "same-origin",
    mode: "same-origin",
    cache: "no-store",
    redirect: "error",
    referrerPolicy: "no-referrer",
    signal,
  });
  if (
    response.status !== 200 ||
    response.headers.get("Content-Type") !== "application/octet-stream"
  )
    throw new Error("No peaks");
  const length = Number(response.headers.get("Content-Length"));
  const descriptor = peakDescriptor(
    response.headers.get("X-Attachment-Peaks"),
    length,
  );
  // Count the bytes that really arrive as well: Content-Length alone is no
  // licence to allocate.
  const reader = response.body.getReader();
  const bytes = new Uint8Array(length);
  let used = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (used + value.length > length) throw new Error("Invalid length");
      bytes.set(value, used);
      used += value.length;
    }
  } finally {
    reader.releaseLock();
  }
  if (used !== length) throw new Error("Invalid length");
  return decodePeaks(descriptor, bytes.buffer);
}

/**
 * The waveform overview of a recording, or null. Each distinct segment
 * occurrence gets its own `peaks` grant (at most 16, read two at a time).
 * Any refusal or malformed reply quietly leaves null, so the plain seek bar
 * stays as it is. A result only counts for the exact project, parent and
 * manifest it was read for.
 */
export default function useRecordingPeaks({
  projectId,
  parent,
  manifest,
  enabled,
}) {
  const [result, setResult] = useState(null);
  const parentKey = JSON.stringify(parent);
  useEffect(() => {
    setResult(null);
    if (!enabled) return undefined;
    const ids = [
      ...new Set(manifest.segments.map((segment) => segment.occurrence_id)),
    ];
    if (ids.length === 0 || ids.length > 16) return undefined;
    const controller = new AbortController();
    const signal = controller.signal;
    async function run() {
      const grants = await resolveAttachments(
        projectId,
        ids.map((occurrence_id) => ({
          occurrence_id,
          parent: JSON.parse(parentKey),
          representation: "peaks",
        })),
        signal,
      );
      if (grants.some((grant) => grant.status !== "ready")) return;
      const byId = new Map();
      let next = 0;
      async function worker() {
        while (next < grants.length && !signal.aborted) {
          const grant = grants[next++];
          byId.set(
            grant.occurrence_id,
            await readPeaks(grant.gateway_path, signal),
          );
        }
      }
      await Promise.all([worker(), worker()]);
      if (!signal.aborted)
        setResult({
          manifest,
          parentKey,
          projectId,
          bars: peakOverview(manifest, byId),
        });
    }
    run().catch(() => controller.abort());
    return () => controller.abort();
  }, [projectId, parentKey, manifest, enabled]);
  return enabled &&
    result?.manifest === manifest &&
    result.parentKey === parentKey &&
    result.projectId === projectId
    ? result.bars
    : null;
}
