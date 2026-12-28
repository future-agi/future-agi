import React, { memo, useMemo } from "react";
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

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("../useVerdicts", () => {
  const kept = { list: [], mine: null, say: vi.fn(), turnOf: vi.fn() };
  return { default: () => kept };
});

import axios from "src/utils/axios";
import { useTopicsConfig } from "src/sections/topics/explore/api/configApi";
import { topicsKeys } from "src/sections/topics/explore/api/topicsKeys";
import { resetTopicLookups } from "src/sections/topics/explore/observe/observeTopicColumn";
import { readConversation } from "../../reader/conversationModel";
import { ReaderContext } from "../../reader/readerContext";
import { Themed } from "../../reader/__tests__/Talk";
import { useSessionEvals } from "../../SessionEvalsList";
import SessionReading from "../SessionReading";
import { refund, talkOf } from "./conversations";

// The reading looks at what the page around it has read. The page's query is
// one and the same with it, on a real client: what is refreshed after a press
// in the reading is still what the server says.

const SETTINGS = {
  status: "live",
  unit: "sessions",
  lenses: [{ id: "want", name: "What people ask" }],
};
const RESULT = { eval_name: "Tone", score: 1, result: "Passed" };
const RESULTS = { total: 1, page: 0, page_size: 100, items: [RESULT] };
const none = () => {};

const Column = memo(function Column() {
  const { exchanges, reading } = useMemo(() => talkOf(refund()), []);
  const shared = useMemo(
    () => ({
      model: readConversation(exchanges),
      wide: true,
      act: { go: none, toWords: none, toClaim: none },
    }),
    [exchanges],
  );
  return (
    <ReaderContext.Provider value={shared}>
      <SessionReading
        projectId="p1"
        reading={reading}
        at={1}
        exchanges={exchanges}
        total={exchanges.length}
        wide
        can
        onOver={none}
        say={none}
      />
    </ReaderContext.Provider>
  );
});

// The page: it is not drawn again by what happens in the reading alone.
function Page({ children }) {
  const settings = useTopicsConfig("p1");
  const evals = useSessionEvals(refund().unit_id);
  return (
    <>
      <output aria-label="Settings">{settings.data?.status ?? "none"}</output>
      <output aria-label="Evals">
        {evals.data?.pages?.[0]?.items?.[0]?.eval_name ?? "none"}
      </output>
      {children}
    </>
  );
}
Page.propTypes = { children: PropTypes.node };

const asked = (part) =>
  axios.get.mock.calls.filter(([url]) => String(url).includes(part)).length;
const settings = () => screen.getByRole("status", { name: "Settings" });
const evals = () => screen.getByRole("status", { name: "Evals" });

let client;
beforeEach(async () => {
  vi.clearAllMocks();
  resetTopicLookups();
  axios.get.mockImplementation(async (url) => ({
    data: {
      result: String(url).includes("/topics/config") ? SETTINGS : RESULTS,
    },
  }));
  axios.post.mockResolvedValue({ data: { result: { undo: { edit_id: 7 } } } });
  client = new QueryClient();
  render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <Themed>
          <Page>
            <Column />
          </Page>
        </Themed>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  await waitFor(() => expect(settings()).toHaveTextContent("live"));
  await waitFor(() => expect(evals()).toHaveTextContent("Tone"));
});

describe("what the page has read, after a press in the reading", () => {
  it("keeps the project's Topics settings when Remove refreshes them", async () => {
    const before = asked("/topics/config");
    await act(async () =>
      fireEvent.click(
        screen.getByRole("button", { name: "Remove from Refund status" }),
      ),
    );
    await waitFor(() =>
      expect(document.querySelector(".claimed")).toHaveTextContent(
        "Removed from Refund status.",
      ),
    );
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(client.getQueryData(topicsKeys.config("p1"))).toEqual(SETTINGS);
    expect(settings()).toHaveTextContent("live");
    // They were read again from the server, and by the page alone.
    expect(asked("/topics/config")).toBe(before + 1);
  });

  it("keeps the session's evals when everything is refreshed", async () => {
    // Drawn again by itself, the reading is the last that spoke for the query.
    fireEvent.click(screen.getByRole("button", { name: "Wrong" }));
    await act(() => client.invalidateQueries());
    expect(evals()).toHaveTextContent("Tone");
    expect(
      client.getQueryData(["sessionEvalLogs", refund().unit_id]).pages,
    ).toEqual([RESULTS]);
  });
});
