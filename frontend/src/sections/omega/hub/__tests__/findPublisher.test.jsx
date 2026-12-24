import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import HubPublishersReviewPage from "../HubPublishersReviewPage";
import me from "../__fixtures__/me-maintainer.json";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));

const BASE = "/omega-hub/v1/review/publishers";
const all = Array.from({ length: 45 }, (_, n) => ({
  handle: `maker-${String(n).padStart(3, "0")}`,
  displayName: `Maker ${n}`,
  tier: "community",
  suspended: false,
}));
const asked = () =>
  calls.filter((call) => call.path === BASE).map((call) => call.params);
const rows = () => screen.queryAllByTestId("hub-publisher-review-row");

// The server's two parameters; one that does not know them sends everything.
const answer = ({ config }) => {
  const { q, limit } = config?.params || {};
  const found = all.filter((p) => !q || p.handle.includes(q));
  return limit ? found.slice(0, limit) : found;
};

const refuse = () => {
  throw Object.assign(new Error("refused"), {
    error: { code: "TEST_REFUSED", message: "Not now" },
    statusCode: 400,
  });
};

async function openAll(publishers = answer) {
  respond([
    ["get", "/omega-hub/v1/me", me],
    ["get", BASE, publishers],
  ]);
  renderAt(<HubPublishersReviewPage />);
  fireEvent.click(await screen.findByRole("tab", { name: "All publishers" }));
  await waitFor(() => expect(rows()).toHaveLength(20));
}

describe("the maintainers' list of publishers", () => {
  it("draws twenty at a time", async () => {
    await openAll();
    expect(asked().at(-1)).toMatchObject({ limit: 21 });
    expect(
      screen.getByText("Showing the first 20 publishers."),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByText("Show 20 more"));
    await waitFor(() => expect(rows()).toHaveLength(40));
    fireEvent.click(screen.getByText("Show 20 more"));
    await waitFor(() => expect(rows()).toHaveLength(45));
    expect(screen.queryByText("Show 20 more")).toBeNull();
  });

  it("finds a publisher once typing pauses", async () => {
    await openAll();
    const field = screen.getByRole("searchbox", { name: "Find a publisher" });
    fireEvent.change(field, { target: { value: "maker-04" } });
    await waitFor(() => expect(rows()).toHaveLength(5));
    expect(asked().at(-1)).toMatchObject({ q: "maker-04", limit: 21 });
    fireEvent.change(field, { target: { value: "nobody" } });
    expect(
      await screen.findByText('No publisher matches "nobody"'),
    ).toBeInTheDocument();
    // The other tab starts without the search.
    fireEvent.click(screen.getByRole("tab", { name: "Verification requests" }));
    await waitFor(() => expect(rows()).toHaveLength(20));
    expect(screen.queryByTestId("hub-find-publisher")).toBeNull();
  });

  it("does not say that nobody matches before the answer is there", async () => {
    let arrive;
    await openAll((request) =>
      request.config?.params?.q === "maker-04"
        ? new Promise((resolve) => {
            arrive = () => resolve(answer(request));
          })
        : answer(request),
    );
    const field = screen.getByRole("searchbox", { name: "Find a publisher" });
    fireEvent.change(field, { target: { value: "nobody" } });
    await screen.findByText('No publisher matches "nobody"');
    fireEvent.change(field, { target: { value: "maker-04" } });
    await waitFor(() => expect(arrive).toBeTypeOf("function"));
    expect(screen.queryByText(/No publisher matches/)).toBeNull();
    arrive();
    await waitFor(() => expect(rows()).toHaveLength(5));
  });

  it("keeps the rows and a note when more of them do not arrive", async () => {
    let fail = true;
    await openAll((request) =>
      fail && request.config?.params?.limit > 21
        ? refuse()
        : answer(request),
    );
    const note = () => screen.getAllByRole("textbox")[0];
    fireEvent.change(note(), { target: { value: "Looks fine" } });
    fireEvent.click(screen.getByText("Show 20 more"));
    const again = await screen.findByText("Try again");
    expect(rows().length).toBeGreaterThanOrEqual(20);
    expect(note()).toHaveValue("Looks fine");
    fail = false;
    fireEvent.click(again);
    await waitFor(() => expect(rows()).toHaveLength(40));
    expect(note()).toHaveValue("Looks fine");
    expect(screen.queryByText("Try again")).toBeNull();
  });

  it("draws no more than twenty of an answer that holds everything", async () => {
    await openAll(() => all);
    expect(screen.getByText("Show 20 more")).toBeVisible();
  });
});
