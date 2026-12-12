import { describe, expect, it } from "vitest";
import { Events } from "src/utils/Mixpanel/EventNames";
import { scrubAnalyticsProperties } from "src/utils/analytics-scrub";

// Every event name, including the grouped ones (e.g. observeTabsClicked).
const allNames = (value) =>
  typeof value === "string"
    ? [value]
    : Object.values(value).flatMap((item) => allNames(item));

describe("Insights hub events", () => {
  it.each([
    ["insightsHubViewed", "insights_hub_viewed"],
    ["insightsHubTabChanged", "insights_hub_tab_changed"],
    ["topicsTopicOpened", "topics_topic_opened"],
    ["topicsBridgeClicked", "topics_bridge_clicked"],
  ])("defines %s as %s, used by no other event", (key, name) => {
    expect(Events[key]).toBe(name);
    expect(allNames(Events).filter((value) => value === name)).toHaveLength(1);
  });

  it("sends its properties through the scrubber unchanged", () => {
    const viewed = { project_id: "p1", tab: "reports" };
    const pick = { project_id: null, tab: "ask" };
    const changed = { project_id: "p1", from_tab: "reports", to_tab: "ask" };
    expect(scrubAnalyticsProperties(viewed)).toEqual(viewed);
    expect(scrubAnalyticsProperties(pick)).toEqual(pick);
    expect(scrubAnalyticsProperties(changed)).toEqual(changed);
  });
});
