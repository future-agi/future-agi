/**
 * Where playback stands, in seconds, held outside React: the media reports it
 * many times a second, and only what shows it should render again. Read it with
 * `useSyncExternalStore(clock.subscribe, …)`, picking the least that is shown.
 */
export interface PlaybackClock {
  get: () => number;
  set: (seconds: number) => void;
  subscribe: (listener: () => void) => () => void;
}

export function createPlaybackClock(): PlaybackClock {
  let current = 0;
  const listeners = new Set<() => void>();
  return {
    get: () => current,
    set: (seconds) => {
      if (seconds === current) return;
      current = seconds;
      listeners.forEach((listener) => listener());
    },
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
  };
}
