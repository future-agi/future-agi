// One short relative-time form for every Leaderboards screen: "24 minutes ago",
// the form the list uses. Under a minute it reads "a moment ago" rather than a
// count of seconds ("0 seconds ago").
import { fToNowStrict } from "src/utils/format-time";

const MOMENT_MS = 60 * 1000;

export const agoText = (when) => {
  const at = when == null ? NaN : new Date(when).getTime();
  if (Number.isFinite(at) && Math.abs(Date.now() - at) < MOMENT_MS)
    return "a moment ago";
  return fToNowStrict(when);
};
