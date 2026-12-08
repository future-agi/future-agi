import React, { createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render } from "src/utils/test-utils";
import useFalconStore from "src/sections/falcon-ai/store/useFalconStore";
import useImagineStore from "../useImagineStore";
import ImagineChatPanel from "../ImagineChatPanel";

const mocks = vi.hoisted(() => ({ sendChat: vi.fn() }));

vi.mock("src/sections/falcon-ai/hooks/useFalconSocket", () => ({
  useFalconSocket: () => ({ sendChat: mocks.sendChat, sendStop: vi.fn() }),
}));

vi.mock("src/sections/falcon-ai/hooks/useFalconAPI", () => ({
  createConversation: vi.fn(),
}));

vi.mock("src/sections/falcon-ai/components/MessageList", () => ({
  default: () => null,
}));

vi.mock("src/sections/falcon-ai/components/ChatInput", () => ({
  default: () => null,
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));

describe("ImagineChatPanel request origin", () => {
  beforeEach(() => {
    useFalconStore.getState().resetAll();
    useImagineStore.getState().reset();
    useImagineStore.getState().setConversationId("conversation-1");
  });

  afterEach(() => {
    vi.clearAllMocks();
    useImagineStore.getState().reset();
    useFalconStore.getState().resetAll();
  });

  it("stamps a request with the project, trace and view it was sent from", async () => {
    const ref = createRef();
    const panel = (traceId) => (
      <ImagineChatPanel
        ref={ref}
        traceId={traceId}
        projectId="project-a"
        savedViewId="view-a"
      />
    );
    const { rerender } = render(panel("trace-a"));

    await act(() => ref.current.send("Summarize this trace"));
    // The user moves to the next trace before the reply arrives.
    rerender(panel("trace-b"));

    expect(mocks.sendChat).toHaveBeenCalledWith(
      "Summarize this trace",
      "conversation-1",
      expect.objectContaining({ entity_id: "trace-a" }),
    );
    const reply = useFalconStore
      .getState()
      .messages.find((m) => m.role === "assistant");
    expect(reply.imagineOrigin).toEqual({
      projectId: "project-a",
      traceId: "trace-a",
      viewId: "view-a",
    });
  });
});
