import React from "react";
import PropTypes from "prop-types";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({ default: http }));
vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (template) => template,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => true,
}));
vi.mock("src/sections/topics/explore/observe/useTopicsReadable", () => ({
  useTopicsReadable: () => ({
    readable: true,
    asking: false,
    unit: "sessions",
  }),
}));

import { Themed } from "src/sections/projects/TracesDrawer/reader/__tests__/Talk";
import {
  long,
  refund,
} from "src/sections/projects/TracesDrawer/reading/__tests__/conversations";
import ConversationReader from "../ConversationReader";

// The frame Insights shows a conversation in until the one session screen
// does. What is in it has tests of its own; here, that it is put together: the
// words, the reading laid over them, and the walk.

const TOPIC = { id: "t1", name: "Refund status", lens: "want" };
let data;
let client;
const Wrap = ({ children }) => (
  <MemoryRouter>
    <QueryClientProvider client={client}>
      <Themed>{children}</Themed>
    </QueryClientProvider>
  </MemoryRouter>
);
Wrap.propTypes = { children: PropTypes.node };
const mount = async (props = {}) => {
  const ui = (now) => (
    <ConversationReader
      onClose={vi.fn()}
      projectId="p1"
      rowData={{ session_id: data.unit_id }}
      {...props}
      {...now}
    />
  );
  const page = render(ui(), { wrapper: Wrap });
  // The part that draws a reading is loaded with the first one there is.
  await waitFor(
    () => expect(document.querySelector(".turn, .gone")).not.toBeNull(),
    { timeout: 10000 },
  );
  return { ...page, again: (now) => page.rerender(ui(now)) };
};
const known = () => ({
  unit_id: data.unit_id,
  outcome: data.outcome,
  diagnosis: data.diagnosis,
  chips: [],
});
const key = (name) =>
  fireEvent.keyDown(document.querySelector(".reader"), { key: name });

beforeEach(() => {
  vi.clearAllMocks();
  data = refund();
  client = new QueryClient();
  http.get.mockImplementation((url, { params }) =>
    Promise.resolve({
      data: {
        result: params.words === false ? { ...data, turns: [] } : data,
      },
    }),
  );
});

describe("a conversation in Insights", () => {
  it("opens from its topic at the turn that broke, the others folded", async () => {
    data = long(12, 5);
    await mount({ topic: TOPIC, known: known(), awaitsReading: true });
    expect(
      await screen.findByRole("heading", { name: "Refund claimed too early" }),
    ).toBeVisible();
    expect(document.querySelector("#turn-5 .here")).toHaveTextContent(
      "Broke here",
    );
    expect(document.querySelectorAll(".reply.open")).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Show replies" })).toBeVisible();
  });

  it("opens there also where only the reading's answer is in time", async () => {
    data = long(12, 5);
    let send;
    http.get.mockImplementation((url, { params }) =>
      params.words === false
        ? new Promise((resolve) => {
            send = () => resolve({ data: { result: { ...data, turns: [] } } });
          })
        : Promise.resolve({ data: { result: data } }),
    );
    // From a link: its row is not known yet.
    render(
      <ConversationReader
        onClose={vi.fn()}
        projectId="p1"
        rowData={{ session_id: data.unit_id }}
        topic={TOPIC}
        awaitsReading
      />,
      { wrapper: Wrap },
    );
    await waitFor(() => expect(send).toBeDefined());
    // The words wait for it, and nothing says that they are there.
    expect(document.querySelector(".turn")).toBeNull();
    await act(async () => send());
    await waitFor(
      () => expect(document.querySelector("#turn-5 .here")).not.toBeNull(),
      { timeout: 10000 },
    );
    // Laid over in full: nobody has seen the words without it.
    expect(document.querySelector(".turn.soft")).toBeNull();
  });

  it("opens from the map at its beginning, every reply open", async () => {
    data = long(4, 3);
    await mount({ topic: { name: "Refund status", lens: "want" } });
    expect(document.querySelectorAll(".reply.open")).toHaveLength(4);
    expect(screen.getByRole("button", { name: "Fold replies" })).toBeVisible();
  });

  it("opens at the turn a link names by its trace", async () => {
    data = long(12, 5);
    await mount({ topic: TOPIC, known: known(), at: { traceId: "t-9" } });
    expect(document.querySelector("#turn-9 .reply")).toHaveClass("open");
    expect(document.querySelector("#turn-9")).toHaveClass("at");
  });

  it("goes on with J and K, and says where one is", async () => {
    const onOpen = vi.fn();
    const walk = {
      index: 1,
      total: 3,
      which: "that ended badly",
      prevId: "a",
      nextId: "c",
      nameAt: (step) => (step > 0 ? "Wrong order cancelled" : ""),
      onOpen,
    };
    await mount({ topic: TOPIC, known: known(), walk });
    expect(
      screen.getByRole("button", { name: /^2 of 3 that ended badly/ }),
    ).toBeVisible();
    key("j");
    expect(onOpen).toHaveBeenLastCalledWith("c");
    key("k");
    expect(onOpen).toHaveBeenLastCalledWith("a");
  });

  it("counts as opened what was in sight for a second", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const onSeen = vi.fn();
      await mount({ topic: TOPIC, known: known(), onSeen });
      expect(onSeen).not.toHaveBeenCalled();
      await act(() => vi.advanceTimersByTimeAsync(1100));
      expect(onSeen).toHaveBeenCalledWith(data.unit_id);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the reading of one whose words are gone, with its quotes", async () => {
    data = refund({ turns: [], text_missing: true });
    await mount({ topic: TOPIC, known: known() });
    expect(
      await screen.findByText(
        "The words of this session are no longer stored.",
      ),
    ).toBeVisible();
    expect(screen.getByText("“Your refund is done.”")).toBeVisible();
    expect(
      screen.getByRole("heading", { name: "Refund claimed too early" }),
    ).toBeVisible();
  });
});
