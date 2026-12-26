import { useSyncExternalStore, type SVGProps } from "react";

import type { PlaybackClock } from "../../playbackClock";

interface CallPlayheadLineProps extends SVGProps<SVGLineElement> {
  clock: PlaybackClock;
  /** A live call's head sits at its end, not where playback stands. */
  liveSeconds: number | null;
  toX: (seconds: number) => number;
}

/** The timeline's playhead, the one part of it that moves with playback. */
export default function CallPlayheadLine({
  clock,
  liveSeconds,
  toX,
  ...line
}: CallPlayheadLineProps) {
  const seconds = useSyncExternalStore(clock.subscribe, clock.get);
  const x = toX(liveSeconds ?? seconds);
  return <line data-testid="call-playhead-line" x1={x} x2={x} {...line} />;
}
