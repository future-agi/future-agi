// A saved Imagine view opened by a Viewer: it shows, and offers neither the
// copy (POST /tracer/saved-views/) nor the new analysis (POST
// /tracer/imagine-analysis/) nor the new conversation (POST
// /falcon-ai/conversations/) the server refuses them
// (futureagi/tracer/tests/test_viewer_saved_view_writes.py).
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import axios from "src/utils/axios";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ImagineTab from "../ImagineTab";
import useImagineStore from "../useImagineStore";

vi.mock("../ImagineChatPanel", async () => {
  const { forwardRef } = await import("react");
  return {
    default: forwardRef(function ChatPanel() {
      return <div>Chat panel</div>;
    }),
  };
});

const VIEW = "858095ba-174e-5b62-a885-8e1b81732aaa";
const TRACE = "trace-a";
// `config.widgets` of a saved view, as stripTraceContent stores them.
const WIDGETS = [
  {
    id: "summary",
    type: "markdown",
    title: "Summary",
    dynamicAnalysis: { prompt: "Summarize this trace" },
  },
];
const REASON =
  "Viewers can't save or share views. Ask a workspace admin for Member access.";

const CHAT_REASON =
  "Viewers can't build views with Imagine. Ask a workspace admin for Member access.";

const tabAs = (role, props) => (
  <AuthContext.Provider
    value={{ user: {}, authenticated: Boolean(role), role }}
  >
    <ImagineTab
      traceId={TRACE}
      projectId="project-1"
      traceData={{ spans: [] }}
      readOnly
      savedViewId={VIEW}
      savedWidgets={WIDGETS}
      savedConversationId={null}
      {...props}
    />
  </AuthContext.Provider>
);
const openAs = (role, props) => {
  useImagineStore
    .getState()
    .setAnalysis(VIEW, TRACE, "summary", "Two slow calls.");
  return render(tabAs(role, props));
};
const save = () => screen.getByRole("button", { name: "Save View" });
const chat = () => screen.getByRole("button", { name: "Chat" });

beforeEach(() => {
  vi.spyOn(axios, "get").mockResolvedValue({
    data: { status: true, result: { analyses: [] } },
  });
  vi.spyOn(axios, "post").mockResolvedValue({
    data: { status: true, result: { analyses: [] } },
  });
});
afterEach(() => {
  axios.get.mockRestore();
  axios.post.mockRestore();
});

describe("a saved Imagine view", () => {
  it.each(["Viewer", "workspace_viewer", "Operator", "workspace_operator"])(
    "is only read by a %s",
    (role) => {
      openAs(role);

      expect(screen.getByText("Two slow calls.")).toBeInTheDocument();
      expect(save()).toBeDisabled();
      expect(screen.getByLabelText(REASON)).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Rerun" })).toBeNull();
      expect(axios.post).not.toHaveBeenCalled();
    },
  );

  // Without a role the account is still loading: nothing is held back.
  it.each(["Owner", "Member", "workspace_member", undefined])(
    "is saved again and rerun by role %s",
    (role) => {
      openAs(role);

      expect(screen.queryByLabelText(REASON)).toBeNull();
      expect(save()).toBeEnabled();
      expect(screen.getByRole("button", { name: "Rerun" })).toBeEnabled();
      fireEvent.click(save());
      expect(screen.getByPlaceholderText("View name")).toBeInTheDocument();
    },
  );
});

describe("the chat of a saved Imagine view", () => {
  // `config.conversation_id` of a view is the id of a conversation, or null.
  const WITH_CHAT = { savedConversationId: "conversation-1" };
  const NEXT_VIEW = { savedViewId: "view-without-chat" };

  it.each(["Viewer", "workspace_viewer", "Operator", "workspace_operator"])(
    "is off for a %s while the view has no conversation",
    (role) => {
      openAs(role);

      expect(chat()).toBeDisabled();
      expect(screen.getByLabelText(CHAT_REASON)).toBeInTheDocument();
      expect(screen.queryByText("Chat panel")).toBeNull();
    },
  );

  it("goes on for a Viewer in the view's own conversation, and shuts on a view without one", () => {
    const { rerender } = openAs("workspace_viewer", WITH_CHAT);

    expect(screen.queryByLabelText(CHAT_REASON)).toBeNull();
    fireEvent.click(chat());
    expect(screen.getByText("Chat panel")).toBeInTheDocument();

    rerender(tabAs("workspace_viewer", NEXT_VIEW));
    expect(screen.queryByText("Chat panel")).toBeNull();
    expect(chat()).toBeDisabled();
    expect(screen.getByLabelText(CHAT_REASON)).toBeInTheDocument();
  });

  it("offers a Viewer no question to send from an empty view", () => {
    openAs("workspace_viewer", { savedWidgets: [] });

    expect(screen.getByText("Imagine with AI")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Summarize this trace" }),
    ).toBeNull();
  });

  // Without a role the account is still loading: nothing is held back.
  it.each(["Owner", "Member", "workspace_member", undefined])(
    "starts without a conversation for role %s",
    (role) => {
      openAs(role, { savedWidgets: [] });

      expect(screen.queryByLabelText(CHAT_REASON)).toBeNull();
      expect(
        screen.getByRole("button", { name: "Summarize this trace" }),
      ).toBeEnabled();
      fireEvent.click(chat());
      expect(screen.getByText("Chat panel")).toBeInTheDocument();
    },
  );
});
