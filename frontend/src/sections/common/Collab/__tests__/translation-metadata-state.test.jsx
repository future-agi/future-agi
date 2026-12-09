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
  notices.notify.mockClear();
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
  vi.restoreAllMocks();
});

it("keeps the grid deep link pending through a failed read and opens targets after retry", async () => {
  const first = deferred();
  const retry = deferred();
  get.mockReturnValueOnce(first.promise).mockReturnValueOnce(retry.promise);
  mount(<Field autoOpen />);
  expect(await screen.findByRole("status")).toHaveTextContent(
    /^Loading translation options…$/,
  );
  expect(screen.getByTestId("translate-param")).toHaveTextContent(/^c1$/);
  expect(screen.queryByTestId("field-translate-to-en")).toBeNull();
  await act(async () => first.reject(unavailable));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    /^Couldn't load translation options\.$/,
  );
  fireEvent.click(
    screen.getByRole("menuitem", { name: "Retry translation options" }),
  );
  await waitFor(() =>
    expect(
      screen.queryByRole("menuitem", { name: "Retry translation options" }),
    ).toBeNull(),
  );
  expect(screen.getByRole("status")).toHaveTextContent(
    /^Loading translation options…$/,
  );
  expect(screen.getByTestId("translate-param")).toHaveTextContent(/^c1$/);
  expect(screen.queryByTestId("field-translate-to-en")).toBeNull();
  await act(async () => retry.resolve(reply()));
  expect(await screen.findByTestId("field-translate-to-en")).toHaveTextContent(
    /^English$/,
  );
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.getByTestId("translate-param")).toBeEmptyDOMElement();
  expect(get.mock.calls).toEqual([
    [url, { params: { row_id: "r1", include_statistics: false } }],
    [url, { params: { row_id: "r1", include_statistics: false } }],
  ]);
  expect(post).not.toHaveBeenCalled();
  expect(notices.notify).not.toHaveBeenCalled();
});

it("keeps a failed field read retryable alongside comments after another failure", async () => {
  get.mockRejectedValueOnce(unavailable).mockRejectedValueOnce(unavailable);
  mount(<Field canComment />);
  await waitFor(() =>
    expect(client.getQueryCache().getAll()[0].state.status).toBe("error"),
  );
  fireEvent.click(
    screen.getByRole("button", { name: "More actions for question" }),
  );
  expect(screen.getByRole("alert")).toHaveTextContent(
    /^Couldn't load translation options\.$/,
  );
  expect(
    screen.getByRole("menuitem", { name: "Comment on this field" }),
  ).toBeVisible();
  fireEvent.click(
    screen.getByRole("menuitem", { name: "Retry translation options" }),
  );
  await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
  await waitFor(() =>
    expect(
      screen.getByRole("menuitem", { name: "Retry translation options" }),
    ).not.toHaveAttribute("aria-disabled", "true"),
  );
  expect(screen.getByRole("alert")).toHaveTextContent(
    /^Couldn't load translation options\.$/,
  );
  expect(screen.queryByTestId("field-translate-to-en")).toBeNull();
  fireEvent.click(
    screen.getByRole("menuitem", { name: "Retry translation options" }),
  );
  fireEvent.click(await screen.findByTestId("field-translate"));
  expect(await screen.findByTestId("field-translate-to-en")).toHaveTextContent(
    /^English$/,
  );
  expect(get).toHaveBeenCalledTimes(3);
  expect(post).not.toHaveBeenCalled();
});

it("replaces stale field targets with a retry when the open menu refresh fails", async () => {
  mount(<Field autoOpen />);
  expect(await screen.findByTestId("field-translate-to-en")).toHaveTextContent(
    /^English$/,
  );
  get.mockRejectedValueOnce(unavailable);
  await act(async () => client.refetchQueries({ type: "active" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    /^Couldn't load translation options\.$/,
  );
  expect(screen.queryByTestId("field-translate-to-en")).toBeNull();
  fireEvent.click(
    screen.getByRole("menuitem", { name: "Retry translation options" }),
  );
  expect(await screen.findByTestId("field-translate-to-en")).toHaveTextContent(
    /^English$/,
  );
  expect(get).toHaveBeenCalledTimes(3);
  expect(post).not.toHaveBeenCalled();
});

it.each([false, true])(
  "explains a genuinely empty field without a read error (retry: %s)",
  async (retry) => {
    get.mockResolvedValue(
      reply({
        ...metadata,
        fields: [{ ...metadata.fields[0], language: null, available: [] }],
      }),
    );
    if (retry) get.mockRejectedValueOnce(unavailable);
    mount(<Field autoOpen />);
    if (retry) {
      fireEvent.click(
        await screen.findByRole("menuitem", {
          name: "Retry translation options",
        }),
      );
    }
    await waitFor(() => expect(notices.notify).toHaveBeenCalledTimes(1));
    expect(notices.notify).toHaveBeenCalledWith(
      "question is empty on Row 1, so there is nothing to translate.",
      { variant: "info" },
    );
    expect(screen.getByTestId("translate-param")).toBeEmptyDOMElement();
    expect(screen.queryByTestId("field-more-question")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
    expect(post).not.toHaveBeenCalled();
  },
);

it("keeps a section header quiet while the read is out, then shows the failure and retries the real metadata query", async () => {
  const first = deferred();
  const retry = deferred();
  get.mockReturnValueOnce(first.promise).mockReturnValueOnce(retry.promise);
  mount(<Section />);
  expect(screen.getByTestId("section")).toBeEmptyDOMElement();
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.queryByTestId("translate-section")).toBeNull();
  await act(async () => first.reject(unavailable));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    /^Couldn't load translation options\.$/,
  );
  fireEvent.click(
    screen.getByRole("button", { name: "Retry translation options" }),
  );
  await waitFor(() =>
    expect(
      screen.queryByRole("button", { name: "Retry translation options" }),
    ).toBeNull(),
  );
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.queryByText(/Loading translation options/)).toBeNull();
  expect(get).toHaveBeenCalledTimes(2);
  await act(async () => retry.resolve(reply()));
  const trigger = await screen.findByRole("button", {
    name: "Translate section",
  });
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("status")).toBeNull();
  fireEvent.click(trigger);
  expect(screen.getByTestId("translate-to-en")).toHaveTextContent(/^English$/);
  expect(get.mock.calls).toEqual([
    [url, { params: { row_id: "r1", include_statistics: false } }],
    [url, { params: { row_id: "r1", include_statistics: false } }],
  ]);
  expect(post).not.toHaveBeenCalled();
});

it("does not offer stale section targets after a refresh failure", async () => {
  mount(<Section />);
  expect(
    await screen.findByRole("button", { name: "Translate section" }),
  ).toBeEnabled();
  get.mockRejectedValueOnce(unavailable);
  await act(async () => client.refetchQueries({ type: "active" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    /^Couldn't load translation options\.$/,
  );
  expect(
    screen.queryByRole("button", { name: "Translate section" }),
  ).toBeNull();
  fireEvent.click(
    screen.getByRole("button", { name: "Retry translation options" }),
  );
  expect(
    await screen.findByRole("button", { name: "Translate section" }),
  ).toBeEnabled();
  expect(get).toHaveBeenCalledTimes(3);
  expect(post).not.toHaveBeenCalled();
});

it("keeps a successful section with no targets empty without a failure or retry", async () => {
  get.mockResolvedValue(
    reply({
      ...metadata,
      fields: [{ ...metadata.fields[0], available: [] }],
    }),
  );
  mount(<Section />);
  await waitFor(() =>
    expect(client.getQueryCache().getAll()[0].state.status).toBe("success"),
  );
  await waitFor(() =>
    expect(screen.getByTestId("section")).toBeEmptyDOMElement(),
  );
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("status")).toBeNull();
  expect(get).toHaveBeenCalledTimes(1);
  expect(post).not.toHaveBeenCalled();
  expect(notices.notify).not.toHaveBeenCalled();
});

it("does not turn a field with translation turned off into loading or retry controls", () => {
  mount(<Field canTranslate={false} />);
  expect(screen.queryByTestId("field-more-question")).toBeNull();
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(get).not.toHaveBeenCalled();
  expect(post).not.toHaveBeenCalled();
});

it("shows no loading line in a section header while the read is pending", async () => {
  get.mockReturnValueOnce(deferred().promise);
  mount(<Section />);
  await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.queryByText(/Loading translation options/)).toBeNull();
  expect(screen.getByTestId("section")).toBeEmptyDOMElement();
});
