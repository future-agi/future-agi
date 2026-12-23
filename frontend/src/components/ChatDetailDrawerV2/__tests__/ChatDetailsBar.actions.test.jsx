// "Move to dataset" on a chat opens the Add-data sheet, which no layout of
// this release mounts, so a hosted build leaves it out of the Actions menu.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ChatDetailsBar from "../ChatDetailsBar";

afterEach(() => setLaunchOverrideForTest(null));

const openActions = (data) => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ChatDetailsBar data={data} onAction={vi.fn()} />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: /Actions/ }));
  return screen.getAllByRole("menuitem").map((el) => el.textContent);
};

const CHAT = { id: "call-1", module: "simulate", trace_id: "trace-1" };

describe("chat Actions menu", () => {
  it("offers no Move to dataset on a hosted build", () => {
    setLaunchOverrideForTest({ launch: true });
    expect(openActions(CHAT)).toEqual([
      "Annotate",
      "Add to annotation queue",
      "Add tags",
      "Download raw data",
    ]);
  });

  it("offers it once the sheet is claimed, for a chat with a trace", () => {
    setLaunchOverrideForTest({
      launch: true,
      madeReal: ["dataset.fromProduction"],
    });
    expect(openActions(CHAT)).toContain("Move to dataset");
  });

  it("keeps the trace actions off a chat without a trace", () => {
    expect(openActions({ ...CHAT, trace_id: undefined })).toEqual([
      "Annotate",
      "Add to annotation queue",
      "Download raw data",
    ]);
  });
});
