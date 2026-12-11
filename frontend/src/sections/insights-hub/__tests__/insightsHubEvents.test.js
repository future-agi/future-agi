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
    ["whyExplainerViewed", "why_explainer_viewed"],
    ["whyChipOpened", "why_chip_opened"],
    ["whyActionClicked", "why_action_clicked"],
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

  it("sends the explainer's properties through the scrubber unchanged", () => {
    const viewed = {
      project_id: "p1",
      explanation_id: "e1",
      verdict_kind: "cause",
      family: "agent",
      confidence: "likely",
    };
    const chip = {
      project_id: "p1",
      explanation_id: "e1",
      source: "prompt",
      state: "not_connected",
    };
    const action = {
      project_id: "p1",
      explanation_id: "e1",
      action: "open_prompt",
      verdict_kind: "cause",
    };
    expect(scrubAnalyticsProperties(viewed)).toEqual(viewed);
    expect(scrubAnalyticsProperties(chip)).toEqual(chip);
    expect(scrubAnalyticsProperties(action)).toEqual(action);
  });
});
