import { useSyncExternalStore } from "react";

import { formatCallTime } from "./live/stages/callTimeline";
import type { PlaybackClock } from "./playbackClock";

/** Where playback stands, as `m:ss`; renders once a second while it plays. */
export default function PlaybackTime({ clock }: { clock: PlaybackClock }) {
  const time = useSyncExternalStore(clock.subscribe, () =>
    formatCallTime(clock.get()),
  );
  return <>{time}</>;
}
