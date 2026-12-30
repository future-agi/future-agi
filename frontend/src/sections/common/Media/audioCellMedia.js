// Browser HTMLAudioElement metadata probing and cleanup helpers for grid audio
// cells. Kept separate from AudioCellPlayer so concurrency limiting and
// media-element teardown stay decoupled from React rendering.

// Cap concurrent metadata probes so large or rapidly scrolled grids do not
// flood the browser with simultaneous audio connections.
const MAX_CONCURRENT_PROBES = 4;
let activeProbes = 0;
let drainScheduled = false;
const probeQueue = [];

function scheduleDrain() {
  if (drainScheduled) return;
  drainScheduled = true;
  queueMicrotask(() => {
    drainScheduled = false;
    drainProbeQueue();
  });
}

function drainProbeQueue() {
  while (activeProbes < MAX_CONCURRENT_PROBES && probeQueue.length > 0) {
    const task = probeQueue.shift();
    if (!task.cancelled) {
      activeProbes += 1;
      let released = false;
      const done = () => {
        if (released) return;
        released = true;
        activeProbes -= 1;
        // Defer draining so sibling unmounts in the same commit cancel queued
        // probes before a freed slot wakes them.
        scheduleDrain();
      };
      task.stop = task.start(done);
    }
  }
}

function scheduleProbe(start) {
  const task = { start, cancelled: false, stop: null };
  probeQueue.push(task);
  drainProbeQueue();
  return () => {
    if (task.cancelled) return;
    task.cancelled = true;
    const index = probeQueue.indexOf(task);
    if (index !== -1) {
      probeQueue.splice(index, 1);
      return;
    }
    task.stop?.();
  };
}

// The hosted UI's CSP (vercel.json) restricts media-src to 'self' data: blob:
// https: while connect-src allows http:. Only http:// sources hit that boundary
// and need a fetch -> Blob URL fallback on load error. Self-hosted installs
// (security-headers.conf) allow http: media directly.
export const isHttpUrl = (value) => /^http:\/\//i.test(String(value ?? ""));

export const finiteDurationMs = (value) =>
  Number.isFinite(value) && value >= 0 ? value : null;

export function detachAudio(audio) {
  if (!audio) return;
  if (typeof audio.removeAttribute === "function") {
    audio.removeAttribute("src");
  } else {
    audio.src = "";
  }
}

/**
 * Probe an audio URL's duration with `preload="metadata"` under a bounded
 * concurrency queue, falling back to `resolveBlobUrl` only if a native
 * `http://` load fails. Returns a cancel function that tears down listeners
 * and detaches the probe element immediately.
 */
export function probeAudioMetadata({
  url,
  getBlobUrl,
  resolveBlobUrl,
  onDuration,
}) {
  let cancelled = false;
  const cancelQueued = scheduleProbe((done) => {
    if (cancelled) {
      done();
      return undefined;
    }

    const probe = new Audio();
    probe.preload = "metadata";
    let usedBlob = Boolean(getBlobUrl());
    let teardown = () => {};

    const onLoadedMetadata = () => {
      if (
        !cancelled &&
        Number.isFinite(probe.duration) &&
        probe.duration >= 0
      ) {
        onDuration(probe.duration * 1000);
      }
      teardown();
    };

    const onError = () => {
      if (cancelled) {
        teardown();
        return;
      }
      if (!usedBlob && isHttpUrl(url)) {
        usedBlob = true;
        resolveBlobUrl().then((blobUrl) => {
          if (cancelled || !blobUrl) {
            teardown();
            return;
          }
          probe.src = blobUrl;
        });
        return;
      }
      teardown();
    };

    teardown = () => {
      probe.removeEventListener("loadedmetadata", onLoadedMetadata);
      probe.removeEventListener("error", onError);
      detachAudio(probe);
      done();
    };

    probe.addEventListener("loadedmetadata", onLoadedMetadata);
    probe.addEventListener("error", onError);
    probe.src = getBlobUrl() ?? url;

    return () => {
      cancelled = true;
      teardown();
    };
  });

  return () => {
    cancelled = true;
    cancelQueued();
  };
}

// Stand-in peaks for audio the backend sent no peaks for: seeded from the
// URL so a recording always gets the same shape. Exported for tests.
export function placeholderPeaks(seed, n = 27) {
  let h = 2166136261;
  for (let i = 0; i < seed.length; i += 1) {
    h = Math.imul(h ^ seed.charCodeAt(i), 16777619);
  }
  const out = [];
  for (let i = 0; i < n; i += 1) {
    h = Math.imul(h ^ (h >>> 15), 2246822507) >>> 0;
    out.push(0.25 + ((h % 1000) / 1000) * 0.6);
  }
  return out;
}
