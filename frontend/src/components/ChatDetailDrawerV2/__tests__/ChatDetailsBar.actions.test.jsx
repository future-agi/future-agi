// "Move to dataset" on a chat opens the Add-data sheet, which the dashboard
// layout mounts. It is offered to everyone who may add rows.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ChatDetailsBar from "../ChatDetailsBar";

beforeEach(() => setLaunchOverrideForTest({ launch: true }));
afterEach(() => setLaunchOverrideForTest(null));

const openActions = (data, role = "Member") => {
  render(
    <AuthContext.Provider value={{ authenticated: true, role }}>
      <QueryClientProvider client={new QueryClient()}>
        <ChatDetailsBar data={data} onAction={vi.fn()} />
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
  fireEvent.click(screen.getByRole("button", { name: /Actions/ }));
  return screen.getAllByRole("menuitem").map((el) => el.textContent);
};

const CHAT = { id: "call-1", module: "simulate", trace_id: "trace-1" };

describe("chat Actions menu", () => {
  it("offers Move to dataset on a hosted build, for a chat with a trace", () => {
    expect(openActions(CHAT)).toEqual([
      "Annotate",
      "Add to annotation queue",
      "Move to dataset",
      "Add tags",
      "Download raw data",
    ]);
  });

  it.each(["Viewer", "Operator", "workspace_viewer", "workspace_operator"])(
    "switches off what the server refuses the role %s, as the voice menu does",
    (role) => {
      openActions(CHAT, role);
      const off = screen
        .getAllByRole("menuitem")
        .filter((el) => el.getAttribute("aria-disabled") === "true")
        .map((el) => el.textContent);
      expect(off).toEqual([
        "Add to annotation queue",
        "Move to dataset",
        "Add tags",
      ]);
    },
  );

  // The call detail read sends no trace_id (CallExecutionDetailSerializer).
  it("offers it to a simulated chat for its own messages", () => {
    const transcript = [{ role: "user", messages: ["Hi"], content: null }];
    const chat = { ...CHAT, trace_id: undefined, transcript };
    expect(openActions(chat)).toEqual([
      "Annotate",
      "Add to annotation queue",
      "Move to dataset",
      "Download raw data",
    ]);
  });

  it("keeps it off a chat with neither a trace nor a message", () => {
    const bare = { ...CHAT, trace_id: undefined, transcript: [] };
    expect(openActions(bare)).toEqual([
      "Annotate",
      "Add to annotation queue",
      "Download raw data",
    ]);
  });
});
