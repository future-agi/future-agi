import {
  createTopicsFlag,
  isTopicsTabEnabled,
  TOPICS_TAB_FLAG_WAIT_MS,
  useTopicsTabFlag,
} from "../topicsTabFlag";

export const WHY_EXPLAINER_FLAG = "whyExplainer";
export const WHY_EXPLAINER_FLAG_WAIT_MS = TOPICS_TAB_FLAG_WAIT_MS;

const why = createTopicsFlag(
  WHY_EXPLAINER_FLAG,
  "VITE_WHY_EXPLAINER",
  () => import.meta.env.VITE_WHY_EXPLAINER,
);

export const setWhyExplainerOverride = why.setOverride;

export function isWhyExplainerEnabled() {
  return isTopicsTabEnabled() && why.isEnabled();
}

export function useWhyExplainerFlag() {
  const topics = useTopicsTabFlag();
  const own = why.useFlag();
  return {
    enabled: topics.enabled && own.enabled,
    ready: topics.ready && (!topics.enabled || own.ready),
  };
}

// Keep deep links registered while the organization is being resolved.
// The page itself waits for the affirmative answer before requesting data.
export function useWhyExplainerRoute() {
  const { enabled, ready } = useWhyExplainerFlag();
  return enabled || !ready;
}
