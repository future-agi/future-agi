import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes, useSearchParams } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import FieldCollabMenu from "../FieldCollabMenu";
import useSectionTranslate from "../useSectionTranslate";
import { setCollabOfferForTest } from "../collabOffer";

const notices = vi.hoisted(() => ({ notify: vi.fn() }));
vi.mock("src/sections/common/ux/toast", () => ({ notify: notices.notify }));
vi.mock(
  "src/sections/develop-detail/DataTab/DatapointDrawerV2/useRowViewUrl",
  () => ({ default: () => ({ rowId: "r1" }) }),
);
vi.mock("src/sections/develop-detail/DataTab/DataGrid/useDataGridView", () => ({
  useDataGridView: () => ({ setCollabView: vi.fn() }),
}));

const url = "/model-hub/datasets/d1/translate/";
const metadata = {
  statistics_included: false,
  model: "test-model",
  languages: [{ code: "en", name: "English" }],
  fields: [
    {
      column_id: "c1",
      name: "question",
      language: "es",
      language_name: "Spanish",
      available: ["en"],
      character_count: 4,
    },
  ],
};
const unavailable = {
  response: {
    status: 503,
    data: { status: false, result: "Read unavailable" },
  },
};
const reply = (data = metadata) => ({ data: { status: true, result: data } });
const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
};

// eslint-disable-next-line react/prop-types
function Field({ autoOpen = false, canComment = false, canTranslate = true }) {
  const [params] = useSearchParams();
  return (
    <>
      <span data-testid="translate-param">
        {params.get("rtranslate") ?? ""}
      </span>
      <FieldCollabMenu
        datasetId="d1"
        rowId="r1"
        columnId="c1"
        name="question"
        rowLabel="Row 1"
        autoOpen={autoOpen && params.get("rtranslate") === "c1"}
        canComment={canComment}
        canTranslate={canTranslate}
        onTranslated={() => {}}
      />
    </>
  );
}

function Section() {
  const { menu, block } = useSectionTranslate(["question"]);
  return (
    <section data-testid="section">
      {menu}
      {block}
    </section>
  );
}

let client;
let get;
let post;
function mount(children) {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={["/dashboard/develop/d1?row=r1&rtranslate=c1"]}
      >
        <Routes>
          <Route path="/dashboard/develop/:dataset" element={children} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  setCollabOfferForTest({ all: false, madeReal: ["dataset.collab.translate"] });
  get = vi.spyOn(axios, "get").mockResolvedValue(reply());
  post = vi.spyOn(axios, "post").mockResolvedValue({ data: { result: {} } });
});
afterEach(() => {
  cleanup();
  client.clear();
  setCollabOfferForTest(null);
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("shows no loading line in the section header at first", async () => {
  get.mockReturnValueOnce(deferred().promise);
  mount(<Section />);
  await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.queryByText(/Loading translation options/)).toBeNull();
});

it("keeps the section header empty through a slow read", async () => {
  get.mockReturnValueOnce(deferred().promise);
  mount(<Section />);
  await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  await act(async () => {
    vi.advanceTimersByTime(4000);
  });
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.queryByText(/Loading translation options/)).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("still offers the targets when a slow read finally answers", async () => {
  const slow = deferred();
  get.mockReturnValueOnce(slow.promise);
  mount(<Section />);
  await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  await act(async () => {
    vi.advanceTimersByTime(4000);
  });
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.getByTestId("section")).toBeEmptyDOMElement();
  await act(async () => slow.resolve(reply()));
  expect(
    await screen.findByRole("button", { name: "Translate section" }),
  ).toBeInTheDocument();
});

it("keeps a failed read visible with its retry after a slow load", async () => {
  const slow = deferred();
  get.mockReturnValueOnce(slow.promise);
  mount(<Section />);
  await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  await act(async () => {
    vi.advanceTimersByTime(4000);
  });
  await act(async () => slow.reject(unavailable));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    /^Couldn't load translation options\.$/,
  );
  expect(
    screen.getByRole("button", { name: "Retry translation options" }),
  ).toBeInTheDocument();
});
