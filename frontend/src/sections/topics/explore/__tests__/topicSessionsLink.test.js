import { describe, expect, it } from "vitest";
import {
  readTopicFilter,
  topicListName,
  topicParam,
  topicSessionsLink,
  withoutTopicFilter,
} from "../topicSessionsLink";

const TID = "8f3a51c2-0000-4000-8000-000000000001";

describe("topicSessionsLink", () => {
  it("opens Sessions filtered to the topic, with its name and the way back", () => {
    const link = topicSessionsLink({
      projectId: "p1",
      unit: "sessions",
      lens: "want",
      topicId: TID,
      name: "Refund status",
      back: "/dashboard/insights/p1/topics/want/x?start=a",
    });
    const url = new URL(link, "https://x.invalid");
    expect(url.pathname).toBe("/dashboard/observe/p1/sessions");
    expect(url.searchParams.get("tab")).toBe("sessions");
    expect(url.searchParams.get("topic")).toBe(`want:${TID}`);
    expect(url.searchParams.get("topicName")).toBe("Refund status");
    expect(url.searchParams.get("topicBack")).toBe(
      "/dashboard/insights/p1/topics/want/x?start=a",
    );
  });

  it("opens the Trace list for a project read by traces or calls", () => {
    const link = topicSessionsLink({
      projectId: "p1",
      unit: "traces",
      lens: "short",
      topicId: TID,
    });
    const url = new URL(link, "https://x.invalid");
    expect(url.pathname).toBe("/dashboard/observe/p1/llm-tracing");
    expect(url.searchParams.get("tab")).toBe("traces");
    expect(url.searchParams.get("selectedTab")).toBe("trace");
    expect(topicListName("traces")).toBe("Trace");
    expect(topicListName("sessions")).toBe("Sessions");
  });

  it("sends no link for an id the list can't read, nor a way back outside", () => {
    expect(topicParam("want", "t1")).toBeNull();
    expect(
      topicSessionsLink({ projectId: "p1", lens: "want", topicId: "t1" }),
    ).toBeNull();
    const link = topicSessionsLink({
      projectId: "p1",
      lens: "want",
      topicId: TID,
      back: "https://evil.example/",
    });
    expect(
      new URL(link, "https://x.invalid").searchParams.has("topicBack"),
    ).toBe(false);
  });

  it("reads the filter back, and the address without it", () => {
    const search = `?tab=sessions&topic=want:${TID}&topicName=Refund&topicBack=%2F%2Fevil`;
    expect(readTopicFilter(search)).toEqual({
      param: `want:${TID}`,
      lens: "want",
      topicId: TID,
      name: "Refund",
      back: null,
    });
    expect(readTopicFilter("?topic=want:nope")).toBeNull();
    expect(withoutTopicFilter(search)).toBe("?tab=sessions");
  });
});
