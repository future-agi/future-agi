import { createTopicsFlag } from "./topicsTabFlag";
import {
  isTopicsExploreEnabled,
  useTopicsExploreEnabled,
} from "./topicsExploreFlag";

// Live processing is on by default everywhere (each project still opts in
// separately). Report-backed Topics remains available on deployments where
// live processing is explicitly disabled with VITE_TOPICS_LIVE=off.
const live = createTopicsFlag(
  "topicsLive",
  "VITE_TOPICS_LIVE",
  () => import.meta.env.VITE_TOPICS_LIVE,
  true,
);

export const setTopicsLiveOverride = live.setOverride;

export function isTopicsLiveEnabled() {
  return isTopicsExploreEnabled() && live.isEnabled();
}

export function useTopicsLiveEnabled() {
  const explore = useTopicsExploreEnabled();
  const own = live.useFlag();
  return explore && own.enabled;
}
