import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { setTopicsTabOverride } from "src/sections/topics/topicsTabFlag";
import { setInsightsHubOverride } from "../insightsHubFlag";
import OpenTopicsButton from "../OpenTopicsButton";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const draw = (projectId = "p1") =>
  render(
    <MemoryRouter>
      <OpenTopicsButton projectId={projectId} />
    </MemoryRouter>,
  );

afterEach(() => {
  setInsightsHubOverride(null);
  setTopicsTabOverride(null);
});

describe("Open Topics on Users and Query", () => {
  it("leads to this project's Topics in the hub", () => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    draw();
    expect(screen.getByRole("link", { name: "Open Topics" })).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/topics",
    );
  });

  it.each([
    ["the hub is off", false, true],
    ["Topics is off", true, false],
  ])("is not shown when %s", (_, hub, topics) => {
    setInsightsHubOverride(hub);
    setTopicsTabOverride(topics);
    draw();
    expect(screen.queryByRole("link", { name: "Open Topics" })).toBeNull();
  });

  it("says where it leads on hover", async () => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    draw();
    fireEvent.mouseOver(screen.getByRole("link", { name: "Open Topics" }));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Open Insights › Topics for this project",
    );
  });

  it("is not shown without a project", () => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    draw(null);
    expect(screen.queryByRole("link", { name: "Open Topics" })).toBeNull();
  });
});
