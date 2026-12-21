import {
  createTopicsFlag,
  isTopicsTabEnabled,
  TOPICS_TAB_FLAG_WAIT_MS,
  useTopicsTabFlag,
} from "./topicsTabFlag";

export const TOPICS_EXPLORE_FLAG = "topicsExplore";
export const TOPICS_EXPLORE_FLAG_WAIT_MS = TOPICS_TAB_FLAG_WAIT_MS;

const explore = createTopicsFlag(
  TOPICS_EXPLORE_FLAG,
  "VITE_TOPICS_EXPLORE",
  () => import.meta.env.VITE_TOPICS_EXPLORE,
);

export const setTopicsExploreOverride = explore.setOverride;

export function isTopicsExploreEnabled() {
  return isTopicsTabEnabled() && explore.isEnabled();
}

export function useTopicsExploreFlag() {
  const topics = useTopicsTabFlag();
  const own = explore.useFlag();
  return {
    enabled: topics.enabled && own.enabled,
    ready: topics.ready && (!topics.enabled || own.ready),
  };
}

export function useTopicsExploreEnabled() {
  return useTopicsExploreFlag().enabled;
}
