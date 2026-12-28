import { useLocation } from "react-router-dom";
import { saveReturnToTopic } from "src/sections/simulate/environments/workspace/returnToTopic";
import { withoutCohort } from "../../live/liveCohort";

/**
 * Keeps the way back to the topic's page for the page an environment (or, by
 * `CONNECTING_AGENT`, an agent) opens on: `leadBack(environmentId, waits)`,
 * `waits` while the topic waits for it to be built. It opens the whole topic:
 * a filter that is on lives in this page alone and is gone once it is left
 * (liveCohort.js).
 */
export function useLeadBack({ topic, units, filterText }) {
  const { pathname, search } = useLocation();
  return (environmentId, waits = false) => {
    const params = new URLSearchParams(search);
    params.delete("action");
    params.delete("passes");
    saveReturnToTopic({
      href: `${pathname}${withoutCohort(params)}`,
      name: topic.name,
      environmentId,
      waits,
      filtered: Boolean(filterText),
      units: units.many,
    });
  };
}
