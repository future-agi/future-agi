// The browser's own media elements do the Range buffering here. Whole
// recordings are never decoded or cut up in the page.
const ALIGN_TOLERANCE = 0.025;
const DRIFT_TOLERANCE = 0.12;
const HAVE_FUTURE_DATA = 3;
// When no element has a source (every lane sits in a recorded gap) the window
// still plays, as silent time counted on a wall clock.
const SILENT_TICK_MS = 250;

/**
 * Several media elements played together behind one clock.
 *
 * Every element has a `base`: the clock time where its source's local 0
 * falls (for a segment, the segment's start on the recording timeline). An
 * element with no source is inactive and ignored, which lets lanes whose
 * segments begin and end at different times share one clock. The first
 * active element that is still playing leads the clock; when none is active,
 * a wall clock runs instead. The clock never goes past `limit`. A source that
 * gets there first (or runs out early) waits there, paused, while the others
 * play out their tails. Only once EVERY active source is done does the window
 * pause at `limit` and emit `ended`, so the owner never swaps out a source
 * that is still playing.
 *
 * Events: timeupdate, intent, buffering, play, pause, ended, error.
 */
export default class StreamingPlayback {
  constructor(elements, duration, { wholeFile = false } = {}) {
    this.wholeFile = wholeFile;
    this.elements = elements;
    this.duration = duration;
    this.limit = duration;
    this.time = 0;
    this.playing = false;
    this.starting = false;
    this.wantsPlay = false;
    this.started = false;
    this.disposed = false;
    this.generation = 0;
    this.silent = undefined;
    this.base = elements.map(() => 0);
    this.active = elements.map(() => true);
    this.ended = elements.map(() => false);
    // The path assigned to each element, whether loaded or still held back
    // until Play.
    this.sources = elements.map(() => null);
    this.pendingSources = new Map();
    this.pendingMetadata = new Set();
    this.listeners = new Map();
    this.cleanups = [];
    elements.forEach((element, index) => {
      const listen = (name, handler) => {
        const guarded = (event) => {
          // An element with no source (its lane is in a gap) never changes
          // the shared state.
          if (this.active[index]) handler(event);
        };
        element.addEventListener(name, guarded);
        this.cleanups.push(() => element.removeEventListener(name, guarded));
      };
      listen("loadedmetadata", () => {
        this.pendingMetadata.delete(element);
        this.align();
        void this.resumeWhenReady();
      });
      ["canplay", "seeked"].forEach((name) =>
        listen(name, () => void this.resumeWhenReady()),
      );
      ["waiting", "seeking", "emptied"].forEach((name) =>
        listen(name, () => {
          this.hold();
          this.align();
          // A seeking event can be delivered late, after its seek has
          // already finished, so check readiness again.
          void this.resumeWhenReady();
        }),
      );
      listen("error", () => {
        this.pause();
        this.emit("error");
      });
      listen("timeupdate", () => {
        // Only the leading source moves the clock. A peer that is waiting
        // must never let the clock run ahead of it.
        if (
          !this.playing ||
          this.pendingMetadata.size ||
          this.leader() !== index
        )
          return;
        const at = this.position(index);
        // Chromium fires one last timeupdate before its native ended event.
        // Pausing at that moment stops ended from ever firing, even though
        // every frame was played (for example a 206.5 ms container holding
        // 200 ms of decoded Opus). Let the native end-of-file event arrive;
        // boundaries in the middle of a file stay exact.
        if (at >= this.limit && this.atNativeEnd(index)) return;
        if (
          !this.ready() ||
          this.running().some(
            (other) => Math.abs(this.position(other) - at) > DRIFT_TOLERANCE,
          )
        ) {
          this.hold();
          this.align();
          void this.resumeWhenReady();
          return;
        }
        // The boundary is published only after every source has reached it.
        if (at >= this.limit) {
          this.arrive(index);
          return;
        }
        this.time = Math.min(this.duration, at);
        this.emit("timeupdate", this.time);
      });
      listen("ended", () => {
        // An `ended` queued for a source that has since been replaced (its
        // successor has not reported metadata yet) is stale. A source that
        // is already done just keeps waiting.
        if (this.pendingMetadata.has(element) || this.ended[index]) return;
        this.arrive(index);
      });
    });
  }
  on(event, callback) {
    if (!this.listeners.has(event)) this.listeners.set(event, new Set());
    this.listeners.get(event).add(callback);
    return () => this.listeners.get(event)?.delete(callback);
  }
  emit(event, value) {
    this.listeners.get(event)?.forEach((callback) => callback(value));
  }
  getCurrentTime() {
    return this.time;
  }
  getDuration() {
    return this.duration;
  }
  isPlaying() {
    return this.playing;
  }
  // Active sources that are not done in this window yet (neither waiting at
  // its end nor run out), in lane order.
  running() {
    return this.elements
      .map((_, index) => index)
      .filter((index) => this.active[index] && !this.ended[index]);
  }
  leader() {
    return this.running()[0] ?? -1;
  }
  // Where element `index` currently sits on the recording timeline.
  position(index) {
    return this.base[index] + this.elements[index].currentTime;
  }
  /**
   * Source `index` has reached the end of the window or run out. It is now
   * done and waits there, paused, along with any peer already at the end.
   * While some other source is still short of the end, the clock stays on the
   * earliest of those and nothing moves on: that source's own timeupdate or
   * ended event finishes the window. A seek (setTime) or a new window
   * (configure) clears every mark.
   */
  arrive(index) {
    this.ended[index] = true;
    this.elements[index].pause();
    // A source whose replacement is still loading has no position yet.
    if (this.pendingMetadata.size) return;
    this.running().forEach((other) => {
      if (this.position(other) < this.limit || this.atNativeEnd(other)) return;
      this.ended[other] = true;
      this.elements[other].pause();
    });
    const tails = this.running();
    if (!tails.length) {
      this.reachLimit();
      return;
    }
    this.time = Math.max(
      0,
      Math.min(
        this.limit,
        this.duration,
        ...tails.map((other) => this.position(other)),
      ),
    );
    this.emit("timeupdate", this.time);
  }
  atNativeEnd(index) {
    const element = this.elements[index];
    if (!Number.isFinite(element.duration) || element.duration <= 0)
      return false;
    // A single authorized whole file may carry a few milliseconds of
    // container padding past its decoded frame clock (Ogg Opus pre-skip, for
    // example). The native element may finish that tail, within the usual
    // alignment tolerance. A segment window, a gap or a multitrack boundary is
    // never stretched this way.
    return (
      element.currentTime >= element.duration ||
      (this.wholeFile &&
        this.limit === this.duration &&
        Math.abs(element.duration - this.duration) <= ALIGN_TOLERANCE &&
        element.currentTime >= this.limit)
    );
  }
  ready() {
    return (
      !this.pendingMetadata.size &&
      this.running().every(
        (index) =>
          this.elements[index].readyState >= HAVE_FUTURE_DATA &&
          !this.elements[index].seeking,
      )
    );
  }
  align() {
    this.running().forEach((index) => {
      const element = this.elements[index];
      const local = Math.max(0, this.time - this.base[index]);
      if (
        !this.pendingMetadata.has(element) &&
        element.readyState >= 1 &&
        Math.abs(element.currentTime - local) > ALIGN_TOLERANCE
      )
        element.currentTime = local;
    });
  }
  // Wanting to play and actually playing are kept apart. One stalled or
  // seeking channel pauses EVERY channel at the earliest position, so no
  // unheard audio is ever skipped.
  hold(retainPosition = true) {
    const sources = this.running();
    if (
      retainPosition &&
      (this.playing || this.starting) &&
      !this.pendingMetadata.size &&
      sources.length
    ) {
      this.time = Math.max(
        0,
        Math.min(
          this.limit,
          this.duration,
          ...sources.map((index) => this.position(index)),
        ),
      );
      this.emit("timeupdate", this.time);
    }
    this.stopSilence();
    this.generation += 1;
    this.starting = false;
    this.playing = false;
    this.elements.forEach((element, index) => {
      if (this.active[index]) element.pause();
    });
    this.emit("pause");
    this.emit("buffering", this.wantsPlay);
  }
  setTime(seconds) {
    if (this.disposed || !Number.isFinite(seconds)) return;
    this.hold(false);
    this.time = Math.max(0, Math.min(this.duration, seconds));
    // A seek inside the window rewinds the sources that were done (run out,
    // or waiting at its end).
    this.ended = this.ended.map(() => false);
    this.align();
    this.emit("timeupdate", this.time);
    void this.resumeWhenReady();
  }
  seekTo(progress) {
    this.setTime(progress * this.duration);
  }
  play() {
    if (this.disposed) return Promise.resolve();
    this.wantsPlay = true;
    this.emit("intent", true);
    this.started = true;
    this.loadSources();
    this.emit("buffering", !this.playing);
    return this.resumeWhenReady();
  }
  async resumeWhenReady() {
    if (
      this.disposed ||
      !this.wantsPlay ||
      this.playing ||
      this.starting ||
      !this.ready()
    )
      return;
    if (this.time >= this.limit) {
      this.reachLimit();
      return;
    }
    this.align();
    // Seeking to the held clock may itself need another Range response.
    if (!this.ready()) return;
    const sources = this.running();
    if (!sources.length) {
      this.playing = true;
      this.startSilence();
      this.emit("buffering", false);
      this.emit("play");
      return;
    }
    this.starting = true;
    const generation = ++this.generation;
    try {
      // Start every required channel in the same task, and only once all of
      // them can play.
      await Promise.all(sources.map((index) => this.elements[index].play()));
      if (this.disposed || generation !== this.generation) return;
      this.starting = false;
      if (!this.ready()) {
        this.hold();
        return;
      }
      this.playing = true;
      this.emit("buffering", false);
      this.emit("play");
    } catch {
      if (generation !== this.generation || this.disposed) return;
      this.pause();
      this.emit("error");
    }
  }
  startSilence() {
    this.stopSilence();
    let last = Date.now();
    this.silent = setInterval(() => {
      const now = Date.now();
      this.time = Math.min(this.limit, this.time + (now - last) / 1000);
      last = now;
      this.emit("timeupdate", this.time);
      if (this.time >= this.limit) this.reachLimit();
    }, SILENT_TICK_MS);
  }
  stopSilence() {
    clearInterval(this.silent);
    this.silent = undefined;
  }
  // The window is finished (every source is done, the silent clock ran out,
  // or a seek landed exactly on its end). Stop right there and let the owner
  // move on.
  reachLimit() {
    this.pause();
    this.time = Math.min(this.limit, this.duration);
    this.emit("ended");
  }
  pause() {
    this.wantsPlay = false;
    this.emit("intent", false);
    this.hold();
  }
  /**
   * Points every element at its source for the next window. A null
   * `paths[i]` leaves element i silent and drops its source, freeing the
   * buffer. An unchanged path keeps the bytes already loaded. A new path is
   * held back until Play. Play intent is kept, exactly as for a renewal.
   */
  configure(paths, bases, limit, seconds) {
    if (this.disposed || paths.length !== this.elements.length) return;
    this.hold();
    paths.forEach((path, index) => {
      this.base[index] = bases?.[index] ?? 0;
      if (path === null) {
        this.release(index);
        return;
      }
      this.active[index] = true;
      if (path !== this.sources[index]) {
        this.sources[index] = path;
        this.pendingSources.set(index, path);
      }
    });
    // Chromium may ask for a Range even with preload=none, so src is not set
    // until Play.
    if (this.started) this.loadSources();
    this.limit = Math.min(this.duration, limit ?? this.duration);
    this.setTime(seconds ?? this.time);
  }
  replaceSources(paths) {
    if (this.disposed || paths.length !== this.elements.length) return;
    // Intent is kept even when a renewal lands while buffering, not only
    // during playback.
    this.configure(paths, this.base, this.limit, this.time);
  }
  release(index) {
    const element = this.elements[index];
    this.active[index] = false;
    this.pendingSources.delete(index);
    this.pendingMetadata.delete(element);
    if (this.sources[index] === null) return;
    this.sources[index] = null;
    element.pause();
    element.removeAttribute("src");
    element.load();
  }
  loadSources() {
    this.pendingSources.forEach((path, index) => {
      const element = this.elements[index];
      this.pendingMetadata.add(element);
      // Once the user has asked to play, buffer while paused until the shared
      // barrier opens. With preload=none readiness can never be reached
      // without starting a track.
      element.preload = "auto";
      element.src = path;
      element.load();
    });
    this.pendingSources.clear();
  }
  destroy() {
    if (this.disposed) return;
    this.pause();
    this.disposed = true;
    this.cleanups.forEach((cleanup) => cleanup());
    this.elements.forEach((element) => {
      element.removeAttribute("src");
      element.load();
    });
    this.listeners.clear();
  }
}
