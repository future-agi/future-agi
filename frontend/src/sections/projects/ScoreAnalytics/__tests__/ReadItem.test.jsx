import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { renderWithRouter } from "src/utils/test-utils";
import ReadItem from "../ReadItem";

// A scored trace opened for reading: the exchange that was scored with the
// turns before it, from the session's own read.

const { readQuery } = vi.hoisted(() => ({ readQuery: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  readQuery,
}));

const { traceDetail } = vi.hoisted(() => ({ traceDetail: vi.fn() }));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...asked) => traceDetail(...asked),
}));

const row = (index) => ({
  trace_id: `00000000-0000-0000-0000-00000000000${index}`,
  input: `Question ${index}`,
  output: `Answer ${index}`,
});
const item = { source_type: "trace", trace_id: row(4).trace_id };
const trace = { ...row(4), id: row(4).trace_id, session: "session-1" };
const show = (props) =>
  renderWithRouter(<ReadItem item={item} trace={trace} {...props} />);
const turns = () =>
  screen.getAllByTestId("score-turn").map((turn) => turn.textContent);

beforeEach(() => {
  readQuery.mockReset();
  readQuery.mockResolvedValue({
    data: { result: { response: [1, 2, 3, 4, 5].map(row) } },
  });
});

describe("a scored trace to read", () => {
  it("frames what was scored, after the last turns before it", async () => {
    show();
    const scored = await screen.findByRole("region", {
      name: "What was scored",
    });
    expect(scored).toHaveTextContent("UserQuestion 4AgentAnswer 4");
    expect(turns()).toEqual([
      "UserQuestion 2",
      "AgentAnswer 2",
      "UserQuestion 3",
      "AgentAnswer 3",
      "UserQuestion 4",
      "AgentAnswer 4",
    ]);
    fireEvent.click(
      screen.getByRole("button", { name: "Show 1 earlier exchange" }),
    );
    expect(turns()[0]).toBe("UserQuestion 1");
    // What came after is not what was judged: it is asked for.
    expect(screen.queryByText("Question 5")).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Show what came after, 1 exchange" }),
    );
    expect(turns().at(-1)).toBe("AgentAnswer 5");
  });

  it("says what it does not show of a long session", async () => {
    const long = (from) => ({
      data: {
        result: {
          response: [...Array(50).keys()].map((at) => ({
            ...row(1),
            trace_id: `trace-${from + at}`,
          })),
        },
      },
    });
    const at = (index) => {
      const id = `trace-${index}`;
      return show({
        item: { ...item, trace_id: id },
        trace: { ...trace, id },
      });
    };
    // Among the first fifty: more came after than what is read.
    readQuery.mockResolvedValue(long(0));
    const { unmount } = at(47);
    expect(
      await screen.findByRole("button", { name: "Show the next 2 exchanges" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/is not shown here/)).toBeNull();
    unmount();
    at(70);
    expect(
      await screen.findByText(
        "What came before is not shown here: this is not among the first 50 traces of its session.",
      ),
    ).toBeInTheDocument();
    expect(turns()).toEqual(["UserQuestion 4", "AgentAnswer 4"]);
  });

  it("shows a scored span by its own question and answer", async () => {
    show({
      item: { ...item, source_type: "observation_span", span_id: "llm" },
      entries: [
        {
          observation_span: { id: "root", input: "root", output: "root" },
          children: [
            {
              observation_span: {
                id: "llm",
                input: [{ role: "user", content: "Asked of the model" }],
                output: "Said by the model",
              },
            },
          ],
        },
      ],
    });
    expect(
      await screen.findByRole("region", { name: "What was scored" }),
    ).toHaveTextContent("UserAsked of the modelAgentSaid by the model");
  });

  it("stands without the session, and without one", async () => {
    readQuery.mockRejectedValue(new Error("no"));
    const { unmount } = show({ trace: { ...trace, session: "other" } });
    await waitFor(() => expect(turns()).toHaveLength(2));
    unmount();
    readQuery.mockClear();
    show({ trace: { ...trace, session: null } });
    expect(turns()).toEqual(["UserQuestion 4", "AgentAnswer 4"]);
    expect(readQuery).not.toHaveBeenCalled();
  });

  it("does not wait long for the turns before", async () => {
    let read;
    readQuery.mockReturnValue(
      new Promise((resolve) => {
        read = resolve;
      }),
    );
    show();
    expect(screen.queryByTestId("score-turn")).toBeNull();
    await waitFor(() => expect(turns()).toHaveLength(2), { timeout: 3000 });
    expect(screen.getByRole("status")).toHaveTextContent(
      "Reading what came before",
    );
    read({ data: { result: { response: [3, 4].map(row) } } });
    await waitFor(() => expect(turns()).toHaveLength(4));
    expect(screen.queryByText("Reading what came before")).toBeNull();
  });

  it("reads the next conversation once this one is on the page", async () => {
    traceDetail.mockReturnValue({ data: { trace: { session: "session-2" } } });
    show({ aheadId: "next", projectId: "p1" });
    expect(traceDetail).not.toHaveBeenCalled();
    await waitFor(() => expect(readQuery).toHaveBeenCalledTimes(2));
    expect(traceDetail).toHaveBeenLastCalledWith("next", { projectId: "p1" });
    expect(readQuery.mock.lastCall[0]).toContain("session-2");
    expect(turns()).toHaveLength(6);
  });

  it("does not show the last trace while the next one is read", () => {
    show({ trace: { ...trace, id: row(3).trace_id } });
    expect(screen.queryByTestId("score-turn")).toBeNull();
  });

  it("says where a trace has no words", () => {
    show({ trace: { id: trace.id, session: null, input: "", output: null } });
    const empty = screen.getByText("No text to read here");
    expect(within(empty.parentElement).queryByTestId("score-turn")).toBeNull();
  });
});
