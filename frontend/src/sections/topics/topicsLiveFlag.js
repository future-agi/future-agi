import { createTopicsFlag } from "./topicsTabFlag";
import {
  isTopicsExploreEnabled,
  useTopicsExploreEnabled,
} from "./topicsExploreFlag";

// Live processing is a separate rollout. Report-backed Topics remains
// available on deployments where live processing is explicitly disabled.
const live = createTopicsFlag(
  "topicsLive",
  "VITE_TOPICS_LIVE",
  () => import.meta.env.VITE_TOPICS_LIVE,
  true,
);

export function isTopicsLiveEnabled() {
  return isTopicsExploreEnabled() && live.isEnabled();
}

export function useTopicsLiveEnabled() {
  const explore = useTopicsExploreEnabled();
  const own = live.useFlag();
  return explore && own.enabled;
}
