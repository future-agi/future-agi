// Row comments ship shown, so a deployment that reads the registry (no claim
// needed) offers them: the Row view's Activity tab has the comment box and
// reads the comments routes, and the not-offered sentence is absent.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { setCollabOfferForTest } from "src/sections/common/Collab/collabOffer";

vi.mock("src/api/develop/row-view", async (importOriginal) => ({
  ...(await importOriginal()),
  useRowActivity: () => ({
    data: [],
    isLoading: false,
    isError: false,
    hasNextPage: false,
  }),
}));

const { default: RowActivityTab } = await import("../RowActivityTab");

const SENTENCE = "Row comments are not part of this release.";

const commentsCalls = (spy) =>
  spy.mock.calls.filter(([url]) => String(url).includes("/comments/"));

const mount = (search) => {
  window.history.pushState({}, "", `/dashboard/develop/d1${search}`);
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <RowActivityTab datasetId="d1" rowId="r1" />
    </QueryClientProvider>,
  );
};

let get;
beforeEach(() => {
  // A deployment reading the registry with no claim made.
  setCollabOfferForTest({ all: false, madeReal: [] });
  get = vi.spyOn(axios, "get").mockResolvedValue({
    data: { result: { column_config: [] } },
  });
  vi.spyOn(axios, "post").mockResolvedValue({ data: {} });
});
afterEach(() => {
  cleanup();
  setCollabOfferForTest(null);
  vi.restoreAllMocks();
});

describe("Activity tab where the deployment reads the registry for row comments", () => {
  it("Comment on row's link shows no sentence, and the comments read is sent", async () => {
    // The cell menu's Comment on row opens this link (commentDeepLink).
    mount("?row=r1&rowTab=activity&ract=comments&rcs=open&rcompose=1");
    await waitFor(() => expect(commentsCalls(get).length).toBeGreaterThan(0));
    expect(screen.queryByText(SENTENCE)).toBeNull();
    expect(screen.queryByText(/coming soon/i)).toBeNull();
  });

  it("the sentence is absent from the comments view", async () => {
    mount("?row=r1&rowTab=activity&ract=comments");
    await waitFor(() => expect(commentsCalls(get).length).toBeGreaterThan(0));
    expect(screen.queryByText(SENTENCE)).toBeNull();
  });

  it("the history view shows the comment box and reads the comments", async () => {
    mount("?row=r1&rowTab=activity&ract=all");
    expect(await screen.findByRole("textbox")).toBeTruthy();
    expect(screen.queryByText(SENTENCE)).toBeNull();
    await waitFor(() => expect(commentsCalls(get).length).toBeGreaterThan(0));
  });
});
