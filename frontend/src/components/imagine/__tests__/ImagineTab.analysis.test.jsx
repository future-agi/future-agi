import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import useFalconStore from "src/sections/falcon-ai/store/useFalconStore";
import useImagineStore from "../useImagineStore";

const mocks = vi.hoisted(() => ({
  sockets: [],
  sendChat: vi.fn(),
  createView: vi.fn(),
  createConversation: vi.fn(),
}));

// Each chat panel's socket options, in render order.
vi.mock("src/sections/falcon-ai/hooks/useFalconSocket", () => {
  const useFalconSocket = (options) => {
    mocks.sockets.push(options);
    return { sendChat: mocks.sendChat, sendStop: vi.fn() };
  };
  return { useFalconSocket, default: useFalconSocket };
});

vi.mock(
  "src/sections/falcon-ai/hooks/useFalconAPI",
  async (importOriginal) => ({
    ...(await importOriginal()),
    createConversation: (...args) => mocks.createConversation(...args),
  }),
);

vi.mock("src/sections/falcon-ai/components/MessageList", () => ({
  default: () => null,
}));

vi.mock("src/sections/falcon-ai/components/ChatInput", () => ({
  default: ({ onSend, onStop }) => (
    <>
      <button type="button" onClick={() => onSend("Summarize this trace")}>
        Ask Falcon
      </button>
      <button type="button" onClick={() => onStop?.()}>
        Stop Falcon
      </button>
    </>
  ),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useCreateSavedView: () => ({ mutate: mocks.createView, isPending: false }),
}));

import ImagineTab from "../ImagineTab";

const TRACE_A = "trace-a";
const TRACE_B = "trace-b";
const PROJECT_1 = "project-1";
const PROJECT_2 = "project-2";
const VIEW_1 = "view-1";
const VIEW_2 = "view-2";
const TRACE_DATA = { spans: [] };
const SAVE_PROMPT = "Save this view to run this analysis";

const summaryWidget = (content) => ({
  id: "summary",
  type: "markdown",
  title: "Summary",
  ...(content ? { config: { content } } : {}),
  dynamicAnalysis: { prompt: "Summarize this trace" },
});

const notesWidget = (id, title) => ({
  id,
  type: "markdown",
  title,
  config: { content: `${title} text` },
});

const tab = (props = {}) => (
  <ImagineTab
    traceId={TRACE_A}
    projectId={PROJECT_1}
    traceData={TRACE_DATA}
    savedViewId={null}
    {...props}
  />
);

// Sends a request from the Imagine chat, as the user does.
const ask = async () => {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Ask Falcon" }));
  });
};

// Falcon's widget event, arriving on the chat panel's socket.
const deliver = (
  widget,
  { action = "add", conversationId = "conv-1", messageId } = {},
) => {
  act(() => {
    mocks.sockets[mocks.sockets.length - 1].onWidgetRender({
      conversation_id: conversationId,
      action,
      widget,
      ...(messageId ? { message_id: messageId } : {}),
    });
  });
};

const panelStore = () => mocks.sockets[mocks.sockets.length - 1]?.store;

// Falcon's reply is complete, as its "done" frame tells the chat.
const finish = () => {
  act(() => panelStore()?.getState().setStreaming(false));
};

const saveView = () => {
  fireEvent.click(screen.getByRole("button", { name: "Save View" }));
  fireEvent.click(screen.getByRole("button", { name: "Save view" }));
  expect(mocks.createView).toHaveBeenCalledTimes(1);
  return mocks.createView.mock.calls[0][0];
};

describe("ImagineTab analysis", () => {
  beforeEach(() => {
    mocks.sockets.length = 0;
    mocks.sendChat.mockReset();
    mocks.createView.mockReset();
    enqueueSnackbar.mockClear();
    mocks.createConversation
      .mockReset()
      .mockResolvedValue({ result: { id: "conv-1" } });
    useImagineStore.getState().reset();
    useFalconStore.getState().resetAll();
    vi.spyOn(axios, "post").mockResolvedValue({
      data: { result: { analyses: [] } },
    });
    vi.spyOn(axios, "get").mockResolvedValue({
      data: { result: { analyses: [] } },
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    // Only the axios spies: restoreAllMocks would also undo setupTests' mocks.
    axios.post.mockRestore?.();
    axios.get.mockRestore?.();
    window.history.pushState({}, "", "/");
  });

  describe("an unsaved view", () => {
    it("shows the summary Falcon wrote instead of waiting on analysis", async () => {
      render(tab());
      await ask();
      deliver(summaryWidget("Trace A has no errors."));

      expect(screen.getByText("Trace A has no errors.")).toBeInTheDocument();
      expect(
        screen.queryByText("Analyzing this trace..."),
      ).not.toBeInTheDocument();
      expect(axios.post).not.toHaveBeenCalled();
    });

    it("asks to save the view when there is no summary, and runs nothing", async () => {
      render(tab());
      await ask();
      deliver(summaryWidget());

      expect(screen.getByText(SAVE_PROMPT)).toBeInTheDocument();
      expect(
        screen.queryByText("Analyzing this trace..."),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Rerun" }),
      ).not.toBeInTheDocument();
      expect(axios.post).not.toHaveBeenCalled();
    });

    it("shows a summary only on the trace and project it was written for", async () => {
      const view = render(tab());
      await ask();
      deliver(summaryWidget("Trace A has no errors."));

      view.rerender(tab({ traceId: TRACE_B }));
      expect(
        screen.queryByText("Trace A has no errors."),
      ).not.toBeInTheDocument();
      expect(screen.getByText(SAVE_PROMPT)).toBeInTheDocument();

      // The same trace id in another project shows nothing written for this one
      view.rerender(tab({ projectId: PROJECT_2 }));
      expect(
        screen.queryByText("Trace A has no errors."),
      ).not.toBeInTheDocument();
      expect(screen.queryByText(SAVE_PROMPT)).not.toBeInTheDocument();

      view.rerender(tab());
      expect(screen.getByText("Trace A has no errors.")).toBeInTheDocument();
    });

    it("keeps a reply that arrives after a trace switch with the trace that asked", async () => {
      const view = render(tab());
      await ask();
      view.rerender(tab({ traceId: TRACE_B }));
      deliver(summaryWidget("Trace A has no errors."));

      expect(
        screen.queryByText("Trace A has no errors."),
      ).not.toBeInTheDocument();
      expect(screen.getByText(SAVE_PROMPT)).toBeInTheDocument();

      view.rerender(tab());
      expect(screen.getByText("Trace A has no errors.")).toBeInTheDocument();
    });

    it("sends no second request while the first is answering, so its reply keeps its trace", async () => {
      const view = render(tab());
      await ask();
      view.rerender(tab({ traceId: TRACE_B, projectId: PROJECT_2 }));
      // Like a suggested prompt, this skips the chat input's own lock
      await ask();

      expect(mocks.sendChat).toHaveBeenCalledTimes(1);
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Falcon is still answering. Wait for it to finish or stop it.",
        { variant: "info" },
      );

      deliver(summaryWidget("Trace A has no errors."));
      expect(
        screen.queryByText("Trace A has no errors."),
      ).not.toBeInTheDocument();
      // Written in another project, so not even its save prompt shows here
      expect(screen.queryByText(SAVE_PROMPT)).not.toBeInTheDocument();
      view.rerender(tab());
      expect(screen.getByText("Trace A has no errors.")).toBeInTheDocument();

      // Once that reply is complete, the next request goes out for its trace
      finish();
      view.rerender(tab({ traceId: TRACE_B, projectId: PROJECT_2 }));
      await ask();
      expect(mocks.sendChat).toHaveBeenCalledTimes(2);
      const [, conversationId, context] = mocks.sendChat.mock.lastCall;
      expect(conversationId).toBe("conv-1");
      expect(context.entity_id).toBe(TRACE_B);
      expect(context.extra.projectId).toBe(PROJECT_2);
    });

    it("sends no second request from a chat hidden and shown again while the first is answering", async () => {
      const view = render(tab());
      await ask();
      const chatToggle = () =>
        fireEvent.click(screen.getByRole("button", { name: "Chat" }));
      chatToggle();
      view.rerender(tab({ traceId: TRACE_B }));
      chatToggle();
      await ask();

      expect(mocks.sendChat).toHaveBeenCalledTimes(1);
      // The first request's reply, replayed to the chat's new socket
      deliver(summaryWidget("Trace A has no errors."));
      expect(
        screen.queryByText("Trace A has no errors."),
      ).not.toBeInTheDocument();
      view.rerender(tab());
      expect(screen.getByText("Trace A has no errors.")).toBeInTheDocument();
    });

    it("keeps a reply replayed to a chat hidden and shown again, once", async () => {
      render(tab());
      await ask();
      deliver(notesWidget("notes", "Span notes"));
      const chatToggle = () =>
        fireEvent.click(screen.getByRole("button", { name: "Chat" }));
      chatToggle();
      chatToggle();

      // The chat's new socket replays the run from its start, then goes on
      deliver(notesWidget("notes", "Span notes"));
      deliver(summaryWidget("Trace A has no errors."));

      expect(screen.getAllByText("Span notes")).toHaveLength(1);
      expect(screen.getByText("Trace A has no errors.")).toBeInTheDocument();
    });

    it("creates one conversation when a second request comes while the first creates it", async () => {
      let created;
      mocks.createConversation.mockReturnValueOnce(
        new Promise((resolve) => {
          created = resolve;
        }),
      );
      render(tab());
      await ask();
      await ask();
      await act(async () => created({ result: { id: "conv-1" } }));

      expect(mocks.createConversation).toHaveBeenCalledTimes(1);
      expect(mocks.sendChat).toHaveBeenCalledTimes(1);
    });

    it("sends again after a conversation could not be created", async () => {
      mocks.createConversation.mockRejectedValueOnce(new Error("offline"));
      render(tab());
      await ask();
      expect(mocks.sendChat).not.toHaveBeenCalled();

      await ask();
      expect(mocks.createConversation).toHaveBeenCalledTimes(2);
      expect(mocks.sendChat).toHaveBeenCalledTimes(1);
    });

    it("keeps a replayed reply off a request the closed socket never sent", async () => {
      const view = render(tab());
      await ask();
      deliver(summaryWidget("Trace A has no errors."));
      finish();

      // The socket is reconnecting, so this request on trace B goes nowhere
      mocks.sendChat.mockReturnValueOnce(false);
      view.rerender(tab({ traceId: TRACE_B, projectId: PROJECT_2 }));
      await ask();

      expect(panelStore().getState().isStreaming).toBe(false);
      expect(panelStore().getState().messages.at(-1).error).toBe(
        "Falcon isn't connected. Try again in a moment.",
      );
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Falcon isn't connected. Try again in a moment.",
        { variant: "warning" },
      );

      // The reopened socket replays the first request's run
      deliver(summaryWidget("Trace A has no errors."), { action: "update" });
      expect(
        screen.queryByText("Trace A has no errors."),
      ).not.toBeInTheDocument();
      view.rerender(tab());
      expect(screen.getByText("Trace A has no errors.")).toBeInTheDocument();
    });

    it("shows the next trace's own reply even when its text matches", async () => {
      const view = render(tab());
      await ask();
      deliver(summaryWidget("No errors found."));
      finish();
      expect(screen.getByText("No errors found.")).toBeInTheDocument();

      view.rerender(tab({ traceId: TRACE_B }));
      expect(screen.queryByText("No errors found.")).not.toBeInTheDocument();
      await ask();
      deliver(summaryWidget("No errors found."), { action: "update" });
      expect(screen.getByText("No errors found.")).toBeInTheDocument();
    });

    it("keeps a summary's trace when a later reply only renames it", async () => {
      const view = render(tab());
      await ask();
      deliver(summaryWidget("Trace A has no errors."));
      finish();

      view.rerender(tab({ traceId: TRACE_B }));
      await ask();
      deliver({ id: "summary", title: "Findings" }, { action: "update" });
      expect(screen.getByText("Findings")).toBeInTheDocument();
      expect(
        screen.queryByText("Trace A has no errors."),
      ).not.toBeInTheDocument();

      view.rerender(tab());
      expect(screen.getByText("Trace A has no errors.")).toBeInTheDocument();
    });

    it("moves a half-width widget without changing its row or spans", async () => {
      render(tab());
      await ask();
      const notes = {
        ...notesWidget("notes", "Trace A notes"),
        position: { row: 1, col: 0, colSpan: 6, rowSpan: 2 },
      };
      deliver(notes);
      // Falcon sends only the position keys that change.
      deliver(
        { id: "notes", type: "markdown", position: { col: 6 } },
        { action: "update" },
      );

      expect(saveView().config.widgets).toEqual([
        { ...notes, position: { row: 1, col: 6, colSpan: 6, rowSpan: 2 } },
      ]);
    });

    it("ignores widgets for a conversation its chat did not ask in", async () => {
      render(tab());
      await ask();
      deliver(notesWidget("other", "Other chat notes"), {
        conversationId: "conv-other",
      });

      expect(screen.queryByText("Other chat notes")).not.toBeInTheDocument();
      expect(screen.getByText("Imagine with AI")).toBeInTheDocument();
    });

    it("saves a reusable view without a summary written for another trace", async () => {
      const view = render(tab());
      await ask();
      deliver(summaryWidget("Trace A has no errors."));
      view.rerender(tab({ traceId: "trace-c" }));
      expect(
        screen.queryByText("Trace A has no errors."),
      ).not.toBeInTheDocument();

      const payload = saveView();

      expect(payload.project_id).toBe(PROJECT_1);
      expect(payload.config.widgets).toEqual([
        {
          id: "summary",
          type: "markdown",
          title: "Summary",
          config: {},
          dynamicAnalysis: { prompt: "Summarize this trace" },
        },
      ]);
      const sent = JSON.stringify(payload);
      expect(sent).not.toContain("Trace A has no errors.");
      expect(sent).not.toContain("_source");
      expect(sent).not.toContain(TRACE_A);
    });

    it("keeps its widgets and conversation when its host remounts the tab", async () => {
      const first = render(tab());
      await ask();
      deliver(notesWidget("draft", "Draft notes"));
      first.unmount();

      render(tab());

      expect(screen.getByText("Draft notes")).toBeInTheDocument();
      expect(useImagineStore.getState().conversationId).toBe("conv-1");
    });

    it("drops a reply to a request sent from the previous view", async () => {
      const view = render(tab());
      await ask();
      view.rerender(
        tab({
          savedViewId: VIEW_1,
          savedWidgets: [notesWidget("saved", "Saved notes")],
        }),
      );
      deliver(notesWidget("late", "Late draft notes"));

      expect(screen.getByText("Saved notes")).toBeInTheDocument();
      expect(screen.queryByText("Late draft notes")).not.toBeInTheDocument();
    });

    it("starts an empty draft when a new Imagine tab is opened", async () => {
      render(tab());
      await ask();
      deliver(notesWidget("draft", "Draft notes"));
      expect(screen.getByText("Draft notes")).toBeInTheDocument();

      act(() => useImagineStore.getState().reset());

      expect(screen.queryByText("Draft notes")).not.toBeInTheDocument();
      expect(screen.getByText("Imagine with AI")).toBeInTheDocument();
    });
  });

  describe("a saved view", () => {
    it("runs its analysis once, under its own view and the caller's project", async () => {
      // Outside Observe: the project comes from the caller, not the URL.
      window.history.pushState({}, "", "/dashboard/annotations/queues/q-1");
      const ids = {
        saved_view_id: "7d0c1f7e-3a52-4c55-9d43-0c8b8f7f2a11",
        trace_id: "0b6f5f9e-8a1d-4a63-b8f3-2f4f6c1d9e20",
        project_id: "5a2e9c34-71b0-4f0e-a6d5-9c8e7b6a5f43",
      };
      const request = {
        ...ids,
        widgets: [{ widget_id: "summary", prompt: "Summarize this trace" }],
      };
      // Like the endpoint: only a request with its project is accepted, and
      // only an accepted request ever completes.
      const accepted = [];
      axios.post.mockImplementation(async (url, body) => {
        if (url !== endpoints.imagineAnalysis.trigger || !body.project_id) {
          throw new Error("project_id is required");
        }
        accepted.push(body);
        return {
          data: {
            result: {
              analyses: [{ widget_id: "summary", status: "pending" }],
            },
          },
        };
      });
      axios.get.mockImplementation(async (url, { params }) => {
        const done = accepted.some(
          (b) =>
            b.saved_view_id === params.saved_view_id &&
            b.trace_id === params.trace_id,
        );
        return {
          data: {
            result: {
              analyses: [
                done
                  ? {
                      widget_id: "summary",
                      status: "completed",
                      content: "Most latency is in the retriever.",
                    }
                  : { widget_id: "summary", status: "pending" },
              ],
            },
          },
        };
      });
      vi.useFakeTimers();

      render(
        tab({
          traceId: ids.trace_id,
          projectId: ids.project_id,
          savedViewId: ids.saved_view_id,
          savedWidgets: [summaryWidget()],
          readOnly: true,
        }),
      );
      expect(screen.getByText("Analyzing this trace...")).toBeInTheDocument();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      await act(async () => {});

      expect(axios.post).toHaveBeenCalledTimes(1);
      expect(axios.post).toHaveBeenCalledWith(
        endpoints.imagineAnalysis.trigger,
        request,
      );
      expect(
        screen.getByText("Most latency is in the retriever."),
      ).toBeInTheDocument();

      // Rerun sends rerun: true and replaces the cached text once polled
      axios.get.mockResolvedValueOnce({
        data: {
          result: {
            analyses: [
              {
                widget_id: "summary",
                status: "completed",
                content: "Fresh rerun latency breakdown.",
              },
            ],
          },
        },
      });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Rerun" }));
      });
      expect(axios.post).toHaveBeenCalledTimes(2);
      expect(axios.post).toHaveBeenLastCalledWith(
        endpoints.imagineAnalysis.trigger,
        { ...request, rerun: true },
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      await act(async () => {});
      expect(
        screen.getByText("Fresh rerun latency breakdown."),
      ).toBeInTheDocument();
    });

    it("waits for a slow rerun POST before polling so stale completed rows are not written back", async () => {
      const ids = {
        saved_view_id: VIEW_1,
        trace_id: TRACE_A,
        project_id: PROJECT_1,
      };
      useImagineStore
        .getState()
        .setAnalysis(VIEW_1, TRACE_A, "summary", "Old completed answer.");

      let resolveRerun;
      axios.post.mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveRerun = resolve;
          }),
      );
      axios.get.mockResolvedValue({
        data: {
          result: {
            analyses: [
              {
                widget_id: "summary",
                status: "completed",
                content: "New rerun answer.",
              },
            ],
          },
        },
      });
      vi.useFakeTimers();

      render(
        tab({
          traceId: ids.trace_id,
          projectId: ids.project_id,
          savedViewId: ids.saved_view_id,
          savedWidgets: [summaryWidget()],
          readOnly: true,
        }),
      );
      expect(screen.getByText("Old completed answer.")).toBeInTheDocument();

      // Clicking Rerun clears cache and starts a single rerun POST without firing a duplicate trigger or premature poll.
      fireEvent.click(screen.getByRole("button", { name: "Rerun" }));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      expect(axios.post).toHaveBeenCalledTimes(1);
      expect(axios.post).toHaveBeenCalledWith(
        endpoints.imagineAnalysis.trigger,
        expect.objectContaining({
          saved_view_id: VIEW_1,
          trace_id: TRACE_A,
          rerun: true,
        }),
      );
      expect(axios.get).not.toHaveBeenCalled();

      // Once the rerun POST finishes, polling starts and loads the new content.
      await act(async () => {
        resolveRerun({
          data: {
            result: {
              analyses: [{ widget_id: "summary", status: "running" }],
            },
          },
        });
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      await act(async () => {});
      expect(axios.get).toHaveBeenCalledTimes(1);
      expect(screen.getByText("New rerun answer.")).toBeInTheDocument();
    });

    it("waits for a slow first-run POST prior to starting its polling interval", async () => {
      axios.post.mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            setTimeout(
              () =>
                resolve({
                  data: {
                    result: {
                      analyses: [{ widget_id: "summary", status: "running" }],
                    },
                  },
                }),
              5000,
            );
          }),
      );
      axios.get.mockResolvedValueOnce({
        data: {
          result: {
            analyses: [
              {
                widget_id: "summary",
                status: "completed",
                content: "First-run answer.",
              },
            ],
          },
        },
      });
      vi.useFakeTimers();

      render(
        tab({
          traceId: TRACE_A,
          projectId: PROJECT_1,
          savedViewId: VIEW_1,
          savedWidgets: [summaryWidget()],
          readOnly: true,
        }),
      );

      await act(async () => {
        await vi.advanceTimersByTimeAsync(4999);
      });
      expect(axios.get).not.toHaveBeenCalled();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(axios.post).toHaveBeenCalledTimes(1);
      expect(axios.get).not.toHaveBeenCalled();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      expect(screen.getByText("First-run answer.")).toBeInTheDocument();
    });

    it("shows a completed shared analysis after a forbidden trigger", async () => {
      axios.post.mockRejectedValueOnce({
        status: false,
        statusCode: 403,
        message: "forbidden",
      });
      axios.get.mockResolvedValueOnce({
        data: {
          result: {
            analyses: [
              {
                widget_id: "summary",
                status: "completed",
                content: "Shared summary content",
              },
            ],
          },
        },
      });

      render(
        tab({
          savedViewId: VIEW_1,
          savedWidgets: [summaryWidget()],
          readOnly: true,
        }),
      );

      expect(
        await screen.findByText("Shared summary content"),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(
          /This request was refused because it is not authorized/,
        ),
      ).not.toBeInTheDocument();
    });

    it("shows a readable failure when the analysis request is refused and GET has no row", async () => {
      axios.post.mockRejectedValueOnce({
        status: false,
        statusCode: 403,
        message: "forbidden",
      });

      render(
        tab({
          savedViewId: VIEW_1,
          savedWidgets: [summaryWidget()],
          readOnly: true,
        }),
      );

      expect(
        await screen.findByText(
          /This request was refused because it is not authorized/,
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText(/Click Rerun/)).not.toBeInTheDocument();
      expect(axios.get).toHaveBeenCalledTimes(1);
    });

    it("shows a readable failure when the analysis request returns a server error", async () => {
      axios.post.mockRejectedValueOnce({
        status: false,
        statusCode: 500,
        message: "server error",
      });

      render(
        tab({
          savedViewId: VIEW_1,
          savedWidgets: [summaryWidget()],
          readOnly: true,
        }),
      );

      expect(
        await screen.findByText(/The analysis request failed with status 500/),
      ).toBeInTheDocument();
    });

    it.each(["403 Client Error", "Forbidden"])(
      "keeps the retry hint when an analysis failed with %s",
      async (error) => {
        axios.post.mockResolvedValueOnce({
          data: {
            result: {
              analyses: [{ widget_id: "summary", status: "failed", error }],
            },
          },
        });

        render(
          tab({
            savedViewId: VIEW_1,
            savedWidgets: [summaryWidget()],
            readOnly: true,
          }),
        );

        expect(
          await screen.findByText(
            `Analysis failed: ${error}. Click Rerun to retry.`,
          ),
        ).toBeInTheDocument();
        expect(
          screen.getByRole("button", { name: "Rerun" }),
        ).toBeInTheDocument();
      },
    );

    it("stops polling when the server returns no analyses", async () => {
      vi.useFakeTimers();

      render(
        tab({
          savedViewId: VIEW_1,
          savedWidgets: [summaryWidget()],
          readOnly: true,
        }),
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      expect(axios.get).toHaveBeenCalledTimes(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(9000);
      });
      expect(axios.post).toHaveBeenCalledTimes(1);
      expect(axios.get).toHaveBeenCalledTimes(1);
    });

    it("keeps polling a pending analysis after a failed trigger and a failed poll", async () => {
      const reply = (analysis) => ({
        data: {
          result: { analyses: [{ widget_id: "summary", ...analysis }] },
        },
      });
      axios.post.mockRejectedValueOnce({
        status: false,
        statusCode: 500,
        message: "server error",
      });
      axios.get
        .mockResolvedValueOnce(reply({ status: "running" }))
        .mockRejectedValueOnce(new Error("network error"))
        .mockResolvedValueOnce(
          reply({ status: "completed", content: "Recovered answer." }),
        );
      vi.useFakeTimers();

      render(
        tab({
          savedViewId: VIEW_1,
          savedWidgets: [summaryWidget()],
          readOnly: true,
        }),
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      expect(axios.get).toHaveBeenCalledTimes(2);
      expect(screen.getByText("Analyzing this trace...")).toBeInTheDocument();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      await act(async () => {});
      expect(screen.getByText("Recovered answer.")).toBeInTheDocument();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(9000);
      });
      expect(axios.get).toHaveBeenCalledTimes(3);
    });

    it("ignores a stale poll after switching traces and keeps polling the new trace", async () => {
      let resolveTraceA;
      let traceBPolls = 0;
      axios.post.mockResolvedValue({
        data: {
          result: {
            analyses: [{ widget_id: "summary", status: "running" }],
          },
        },
      });
      axios.get.mockImplementation((...args) => {
        const { params } = args[1];
        if (params.trace_id === TRACE_A) {
          return new Promise((resolve) => {
            resolveTraceA = resolve;
          });
        }
        traceBPolls += 1;
        return Promise.resolve({
          data: {
            result: {
              analyses: [
                traceBPolls === 1
                  ? { widget_id: "summary", status: "running" }
                  : {
                      widget_id: "summary",
                      status: "completed",
                      content: "Trace B answer.",
                    },
              ],
            },
          },
        });
      });
      vi.useFakeTimers();

      const view = render(
        tab({
          traceId: TRACE_A,
          savedViewId: VIEW_1,
          savedWidgets: [summaryWidget()],
          readOnly: true,
        }),
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      expect(axios.get).toHaveBeenCalledTimes(1);

      view.rerender(
        tab({
          traceId: TRACE_B,
          savedViewId: VIEW_1,
          savedWidgets: [summaryWidget()],
          readOnly: true,
        }),
      );
      await act(async () => {});
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });
      expect(screen.queryByText("Trace B answer.")).not.toBeInTheDocument();

      await act(async () => {
        resolveTraceA({
          data: {
            result: {
              analyses: [
                {
                  widget_id: "summary",
                  status: "completed",
                  content: "Stale Trace A answer.",
                },
              ],
            },
          },
        });
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3000);
      });

      expect(screen.getByText("Trace B answer.")).toBeInTheDocument();
      expect(
        screen.queryByText("Stale Trace A answer."),
      ).not.toBeInTheDocument();
    });

    it("keeps each saved view's own answer on the same trace", async () => {
      axios.post.mockImplementation(async (url, body) => ({
        data: {
          result: {
            analyses: [
              {
                widget_id: "summary",
                status: "completed",
                content:
                  body.saved_view_id === VIEW_1
                    ? "Answer for view one"
                    : "Answer for view two",
              },
            ],
          },
        },
      }));
      const viewTwoWidgets = [
        {
          ...summaryWidget(),
          dynamicAnalysis: { prompt: "List the failed tool calls" },
        },
      ];

      const view = render(
        tab({
          savedViewId: VIEW_1,
          savedWidgets: [summaryWidget()],
          readOnly: true,
        }),
      );
      expect(
        await screen.findByText("Answer for view one"),
      ).toBeInTheDocument();

      view.rerender(
        tab({
          savedViewId: VIEW_2,
          savedWidgets: viewTwoWidgets,
          readOnly: true,
        }),
      );
      expect(
        await screen.findByText("Answer for view two"),
      ).toBeInTheDocument();
      expect(screen.queryByText("Answer for view one")).not.toBeInTheDocument();
      expect(axios.post).toHaveBeenCalledTimes(2);
      expect(axios.post.mock.calls[1][1]).toMatchObject({
        saved_view_id: VIEW_2,
        widgets: [
          { widget_id: "summary", prompt: "List the failed tool calls" },
        ],
      });
    });

    it("opening an empty saved view drops the previous view's widgets and conversation", () => {
      const view = render(
        tab({
          savedViewId: VIEW_1,
          savedWidgets: [notesWidget("notes", "View one notes")],
          savedConversationId: "conv-v1",
          readOnly: true,
        }),
      );
      expect(screen.getByText("View one notes")).toBeInTheDocument();
      expect(useImagineStore.getState().conversationId).toBe("conv-v1");

      view.rerender(
        tab({ savedViewId: VIEW_2, savedWidgets: [], readOnly: true }),
      );

      expect(screen.queryByText("View one notes")).not.toBeInTheDocument();
      expect(screen.getByText("Imagine with AI")).toBeInTheDocument();
      expect(useImagineStore.getState().conversationId).toBeNull();
    });

    it("opening an empty saved view clears its own panel chat without wiping the global Falcon sidebar", () => {
      // Simulate an active Falcon sidebar thread running in the global store.
      useFalconStore.setState({
        currentConversationId: "sidebar-conv",
        messages: [{ id: "sb-1", role: "user", content: "Sidebar question" }],
        isStreaming: true,
        streamingMessageId: "sb-assistant",
      });
      const view = render(
        tab({
          savedViewId: VIEW_1,
          savedWidgets: [notesWidget("notes", "View one notes")],
          savedConversationId: "conv-v1",
          readOnly: true,
        }),
      );
      fireEvent.click(screen.getByRole("button", { name: "Chat" }));
      // Imagine's own panel is answering in view one's thread.
      act(() => {
        panelStore().setState({
          currentConversationId: "conv-v1",
          messages: [{ id: "u0", role: "user", content: "Show errors" }],
          isStreaming: true,
          streamingMessageId: "assistant-1",
        });
      });
      expect(panelStore().getState().messages).toHaveLength(1);

      view.rerender(
        tab({ savedViewId: VIEW_2, savedWidgets: [], readOnly: true }),
      );

      // The panel's own chat resets cleanly.
      const own = panelStore().getState();
      expect(own.currentConversationId).toBeNull();
      expect(own.messages).toEqual([]);
      expect(own.isStreaming).toBe(false);

      // The global Falcon sidebar thread and streaming state remain intact.
      const sidebar = useFalconStore.getState();
      expect(sidebar.currentConversationId).toBe("sidebar-conv");
      expect(sidebar.messages).toHaveLength(1);
      expect(sidebar.isStreaming).toBe(true);
    });

    it("allows Imagine to send even while the global Falcon sidebar is streaming", async () => {
      useFalconStore.setState({
        currentConversationId: "sidebar-conv",
        isStreaming: true,
        streamingMessageId: "sb-assistant",
      });

      render(tab());
      await ask();

      expect(mocks.sendChat).toHaveBeenCalledTimes(1);
      expect(useFalconStore.getState().currentConversationId).toBe(
        "sidebar-conv",
      );
      expect(useFalconStore.getState().isStreaming).toBe(true);
    });

    it("ignores late widget frames from a stopped run after sending the next request", async () => {
      const view = render(tab());
      await ask();
      // Server assigns message_id "msg-1" to the first run.
      act(() => {
        panelStore().getState().setStreaming(true, "msg-1");
      });
      // User clicks Stop, server acknowledges stop, then user switches trace and sends again.
      fireEvent.click(screen.getByRole("button", { name: "Stop Falcon" }));
      finish();

      view.rerender(tab({ traceId: TRACE_B, projectId: PROJECT_2 }));
      await ask();

      // A late frame from the stopped run ("msg-1") arrives in transit — must be dropped.
      deliver(summaryWidget("Stale Trace A reply"), { messageId: "msg-1" });
      expect(
        screen.queryByText("Stale Trace A reply"),
      ).not.toBeInTheDocument();

      // The new run's own reply ("msg-2") renders on Trace B.
      deliver(summaryWidget("Fresh Trace B reply"), { messageId: "msg-2" });
      expect(screen.getByText("Fresh Trace B reply")).toBeInTheDocument();
    });

    it("offers a Save view action in the unsaved analysis prompt", async () => {
      const view = render(tab());
      await ask();
      deliver(summaryWidget("Trace A has no errors."));
      finish();

      // Move to another trace so the unsaved dynamic widget asks to save.
      view.rerender(tab({ traceId: TRACE_B, projectId: PROJECT_1 }));
      expect(screen.getByText(SAVE_PROMPT)).toBeInTheDocument();

      const saveBtn = screen.getByRole("button", { name: "Save view" });
      fireEvent.click(saveBtn);

      // Popover opens with the view name input.
      expect(screen.getByPlaceholderText("View name")).toBeInTheDocument();
    });

    it("saves without folding another view's chat into its prompts", () => {
      useFalconStore.setState({
        currentConversationId: "conv-v1",
        messages: ["Show errors", "Only guardrails", "Add the input"].map(
          (content, i) => ({ id: `u${i}`, role: "user", content }),
        ),
      });
      const view = render(
        tab({
          savedViewId: VIEW_1,
          savedWidgets: [notesWidget("notes", "View one notes")],
          savedConversationId: "conv-v1",
          readOnly: true,
        }),
      );

      view.rerender(
        tab({
          savedViewId: VIEW_2,
          savedWidgets: [summaryWidget()],
          readOnly: true,
        }),
      );
      const payload = saveView();

      expect(payload.config.conversation_id).toBeNull();
      expect(payload.config.widgets[0].dynamicAnalysis).toEqual({
        prompt: "Summarize this trace",
      });
    });
  });

  describe("two drawers open at once", () => {
    it("never show each other's saved views", () => {
      const drawers = (showB) => (
        <>
          <div data-testid="drawer-a">
            {tab({
              savedViewId: VIEW_1,
              savedWidgets: [notesWidget("a", "View A notes")],
              readOnly: true,
            })}
          </div>
          {showB && (
            <div data-testid="drawer-b">
              {tab({
                savedViewId: VIEW_2,
                savedWidgets: [notesWidget("b", "View B notes")],
                readOnly: true,
              })}
            </div>
          )}
        </>
      );
      const view = render(drawers(false));

      view.rerender(drawers(true));
      const drawerB = within(screen.getByTestId("drawer-b"));
      expect(drawerB.getByText("View B notes")).toBeInTheDocument();
      expect(drawerB.queryByText("View A notes")).not.toBeInTheDocument();

      // Uncover A without remounting it
      view.rerender(drawers(false));
      const drawerA = within(screen.getByTestId("drawer-a"));
      expect(drawerA.getByText("View A notes")).toBeInTheDocument();
      expect(drawerA.queryByText("View B notes")).not.toBeInTheDocument();
    });

    it("keep an unsaved drawer's widgets, and start no analysis for its trace", async () => {
      const drawers = (showSaved) => (
        <>
          <div data-testid="draft">{tab({ traceId: "trace-draft" })}</div>
          {showSaved && (
            <div data-testid="saved">
              {tab({
                traceId: "trace-saved",
                savedViewId: VIEW_1,
                savedWidgets: [
                  summaryWidget(),
                  notesWidget("saved", "Saved notes"),
                ],
                readOnly: true,
              })}
            </div>
          )}
        </>
      );
      const view = render(drawers(false));
      await ask();
      deliver(summaryWidget());
      deliver(notesWidget("draft", "Draft notes"));

      view.rerender(drawers(true));
      await act(async () => {});

      const draft = within(screen.getByTestId("draft"));
      expect(draft.getByText("Draft notes")).toBeInTheDocument();
      expect(draft.getByText(SAVE_PROMPT)).toBeInTheDocument();
      expect(draft.queryByText("Saved notes")).not.toBeInTheDocument();
      expect(axios.post).toHaveBeenCalledTimes(1);
      expect(axios.post.mock.calls[0][1]).toMatchObject({
        saved_view_id: VIEW_1,
        trace_id: "trace-saved",
      });

      view.rerender(drawers(false));
      expect(
        within(screen.getByTestId("draft")).getByText("Draft notes"),
      ).toBeInTheDocument();
    });
  });

  describe("content written for another trace or project", () => {
    it("does not show or save a static widget written on another trace and project", async () => {
      const view = render(tab());
      await ask();
      deliver(notesWidget("notes", "Trace A notes"));
      expect(screen.getByText("Trace A notes text")).toBeInTheDocument();

      view.rerender(tab({ traceId: TRACE_B, projectId: PROJECT_2 }));

      expect(screen.queryByText("Trace A notes text")).not.toBeInTheDocument();
      // Nothing is shown, so there is nothing to save.
      const save = screen.getByRole("button", { name: "Save View" });
      expect(save).toBeDisabled();
      fireEvent.click(save);
      expect(mocks.createView).not.toHaveBeenCalled();
    });

    it("shows and saves a static widget written on the trace it is on", async () => {
      render(tab({ traceId: TRACE_B, projectId: PROJECT_2 }));
      await ask();
      deliver(notesWidget("notes", "Trace B notes"));

      expect(screen.getByText("Trace B notes text")).toBeInTheDocument();
      const payload = saveView();
      expect(payload.project_id).toBe(PROJECT_2);
      expect(payload.config.widgets).toEqual([
        notesWidget("notes", "Trace B notes"),
      ]);
    });

    it("keeps a static widget off another trace of the same project, and saves what is shown", async () => {
      const view = render(tab());
      await ask();
      deliver(notesWidget("notes", "Trace A notes"));
      deliver(summaryWidget("Trace A has no errors."));

      view.rerender(tab({ traceId: TRACE_B }));

      expect(screen.queryByText("Trace A notes text")).not.toBeInTheDocument();
      expect(screen.getByText(SAVE_PROMPT)).toBeInTheDocument();
      const payload = saveView();
      expect(payload.config.widgets.map((widget) => widget.id)).toEqual([
        "summary",
      ]);
      expect(JSON.stringify(payload)).not.toContain("Trace A");
    });

    it("asks nothing until the trace's project has loaded", async () => {
      const view = render(tab({ projectId: undefined }));
      await ask();

      expect(mocks.sendChat).not.toHaveBeenCalled();
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "This trace is still loading. Try again in a moment.",
        { variant: "info" },
      );

      // Once the project has loaded, the same question is asked and its
      // reply shows.
      view.rerender(tab());
      await ask();
      deliver(notesWidget("notes", "Scoped notes"));

      expect(mocks.sendChat).toHaveBeenCalledTimes(1);
      expect(screen.getByText("Scoped notes text")).toBeInTheDocument();
    });

    it("shows and saves a span tree on another trace of its project, but not in another project", async () => {
      // A span tree draws the trace on screen; its config is display options.
      const spanTree = {
        id: "tree",
        type: "span_tree",
        title: "Span tree",
        config: { showMetrics: true },
      };
      const view = render(tab());
      await ask();
      deliver(spanTree);

      view.rerender(tab({ projectId: PROJECT_2 }));
      expect(screen.queryByText("Span tree")).not.toBeInTheDocument();

      view.rerender(tab({ traceId: TRACE_B }));
      expect(screen.getByText("Span tree")).toBeInTheDocument();
      expect(saveView().config.widgets).toEqual([spanTree]);
    });
  });

  describe("two unsaved drawers open at once", () => {
    const drawers = ({ showB = true, projectB = PROJECT_2, traceB } = {}) => (
      <>
        <div data-testid="drawer-a">{tab()}</div>
        {showB && (
          <div data-testid="drawer-b">
            {tab({ traceId: traceB ?? TRACE_A, projectId: projectB })}
          </div>
        )}
      </>
    );

    const askFrom = async (drawer) => {
      await act(async () => {
        fireEvent.click(
          within(screen.getByTestId(drawer)).getByRole("button", {
            name: "Ask Falcon",
          }),
        );
      });
    };

    // Falcon's reply, heard on every open chat's socket: one conversation.
    const deliverToAll = (widget) => {
      act(() => {
        mocks.sockets.forEach((socket) =>
          socket.onWidgetRender({
            conversation_id: "conv-1",
            action: "add",
            widget,
          }),
        );
      });
    };

    it("applies a reply only in the drawer that asked, for the same trace id in two projects", async () => {
      render(drawers());
      await askFrom("drawer-a");
      deliverToAll(notesWidget("notes", "Drawer A notes"));
      deliverToAll(summaryWidget("Drawer A summary."));

      const drawerA = within(screen.getByTestId("drawer-a"));
      const drawerB = within(screen.getByTestId("drawer-b"));
      expect(drawerA.getByText("Drawer A notes text")).toBeInTheDocument();
      expect(drawerA.getByText("Drawer A summary.")).toBeInTheDocument();
      expect(
        drawerB.queryByText("Drawer A notes text"),
      ).not.toBeInTheDocument();
      expect(drawerB.queryByText("Drawer A summary.")).not.toBeInTheDocument();
      expect(drawerB.queryByText(SAVE_PROMPT)).not.toBeInTheDocument();
    });

    it("never saves the other drawer's widgets, even in the same project", async () => {
      render(drawers({ projectB: PROJECT_1, traceB: TRACE_B }));
      await askFrom("drawer-a");
      deliverToAll(notesWidget("notes", "Drawer A notes"));
      deliverToAll(summaryWidget("Drawer A summary."));

      const drawerB = within(screen.getByTestId("drawer-b"));
      const save = drawerB.getByRole("button", { name: "Save View" });
      expect(save).toBeDisabled();
      fireEvent.click(save);
      expect(mocks.createView).not.toHaveBeenCalled();
      expect(
        drawerB.queryByText("Drawer A notes text"),
      ).not.toBeInTheDocument();
      expect(drawerB.queryByText(SAVE_PROMPT)).not.toBeInTheDocument();
    });

    it("opens a second drawer on an empty view, not on the first drawer's draft", async () => {
      const view = render(drawers({ showB: false }));
      await askFrom("drawer-a");
      deliverToAll(notesWidget("notes", "Drawer A notes"));

      view.rerender(drawers({ projectB: PROJECT_1 }));

      const drawerB = within(screen.getByTestId("drawer-b"));
      expect(
        drawerB.queryByText("Drawer A notes text"),
      ).not.toBeInTheDocument();
      expect(
        within(screen.getByTestId("drawer-a")).getByText("Drawer A notes text"),
      ).toBeInTheDocument();
    });

    it("keeps the first drawer's draft when another drawer opens it from a saved view", async () => {
      const savedB = {
        savedViewId: VIEW_1,
        savedWidgets: [notesWidget("saved", "Saved notes")],
        readOnly: true,
      };
      const layout = ({ showA = true, b = savedB } = {}) => (
        <>
          {showA && <div data-testid="drawer-a">{tab()}</div>}
          <div data-testid="drawer-b">{tab(b)}</div>
        </>
      );
      const view = render(layout());
      await askFrom("drawer-a");
      deliverToAll(notesWidget("notes", "Drawer A notes"));

      // B leaves its saved view for the unsaved one A is showing
      view.rerender(layout({ b: {} }));
      expect(
        within(screen.getByTestId("drawer-b")).queryByText(
          "Drawer A notes text",
        ),
      ).not.toBeInTheDocument();

      // A's host remounts it, beside B
      view.rerender(layout({ showA: false, b: {} }));
      view.rerender(layout({ b: {} }));
      expect(
        within(screen.getByTestId("drawer-a")).getByText("Drawer A notes text"),
      ).toBeInTheDocument();
    });
  });
});
