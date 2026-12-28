import { NEW_ENVIRONMENT, saveReturnToTopic } from "../returnToTopic";

// An Insights topic waits for the environment that is built next.
export const topicWaits = () =>
  saveReturnToTopic({
    href: "/dashboard/insights/p1",
    name: "Track an order",
    environmentId: NEW_ENVIRONMENT,
    waits: true,
    filtered: false,
    units: "sessions",
  });
