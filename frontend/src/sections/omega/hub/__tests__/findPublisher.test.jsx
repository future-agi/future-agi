import React from "react";
import { configure, fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import HubPublishersReviewPage from "../HubPublishersReviewPage";
import me from "../__fixtures__/me-maintainer.json";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));

// A search waits for the end of the typing first; on a busy machine that and the drawing pass one second.
configure({ asyncUtilTimeout: 5000 });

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

const later = () => {
  const held = {};
  held.arrived = new Promise((resolve) => {
    held.arrive = resolve;
  });
  return held;
};
const found = () => screen.getByTestId("hub-publishers-found").textContent;
const address = () => screen.getByTestId("location").textContent;
const field = () => screen.getByRole("searchbox", { name: "Find a publisher" });

async function openAll(publishers = answer, more = []) {
  respond([
    ["get", "/omega-hub/v1/me", me],
    ["get", BASE, publishers],
    ...more,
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
    fireEvent.change(field(), { target: { value: "maker-04" } });
    await waitFor(() => expect(rows()).toHaveLength(5));
    expect(asked().at(-1)).toMatchObject({ q: "maker-04", limit: 21 });
    fireEvent.change(field(), { target: { value: "nobody" } });
    expect(
      await screen.findByText('No publisher matches "nobody"'),
    ).toBeInTheDocument();
  });

  it("searches the verification requests as well", async () => {
    await openAll();
    fireEvent.change(field(), { target: { value: "maker-04" } });
    // The other tab takes what is typed with it.
    fireEvent.click(screen.getByRole("tab", { name: "Verification requests" }));
    await waitFor(() => expect(rows()).toHaveLength(5));
    expect(field()).toHaveValue("maker-04");
    expect(asked().at(-1)).toMatchObject({
      q: "maker-04",
      verification: "requested",
    });
    fireEvent.change(field(), { target: { value: "nobody" } });
    expect(
      await screen.findByText('No verification request matches "nobody"'),
    ).toBeInTheDocument();
  });

  it("keeps the tab and the search in the address", async () => {
    await openAll();
    fireEvent.change(field(), { target: { value: "maker-04" } });
    await waitFor(() => expect(address()).toBe("/?list=all&q=maker-04"));
    fireEvent.change(field(), { target: { value: "" } });
    await waitFor(() => expect(address()).toBe("/?list=all"));
  });

  it("opens a link to a search", async () => {
    respond([
      ["get", "/omega-hub/v1/me", me],
      ["get", BASE, answer],
    ]);
    renderAt(<HubPublishersReviewPage />, { at: "/?list=all&q=maker-01" });
    await waitFor(() => expect(rows()).toHaveLength(10));
    expect(field()).toHaveValue("maker-01");
    expect(screen.getByRole("tab", { name: "All publishers" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  it("says how many there are", async () => {
    await openAll();
    expect(found()).toBe("More than 20 publishers");
    fireEvent.change(field(), { target: { value: "maker-04" } });
    await waitFor(() => expect(found()).toBe("5 publishers match"));
    fireEvent.change(field(), { target: { value: "maker-044" } });
    await waitFor(() => expect(found()).toBe("1 publisher matches"));
    expect(screen.getByTestId("hub-publishers-found")).toHaveAttribute(
      "role",
      "status",
    );
  });

  it("marks the rows of the search before until the new ones are there", async () => {
    const held = later();
    await openAll((request) =>
      request.config?.params?.q === "maker-04"
        ? held.arrived.then(() => answer(request))
        : answer(request),
    );
    const list = () => screen.getByTestId("hub-publishers-rows");
    expect(list()).not.toHaveAttribute("aria-busy");
    fireEvent.change(field(), { target: { value: "maker-04" } });
    await waitFor(() => expect(list()).toHaveAttribute("aria-busy", "true"));
    expect(found()).toBe("Loading…");
    expect(screen.queryByText("Show 20 more")).toBeNull();
    held.arrive();
    await waitFor(() => expect(rows()).toHaveLength(5));
    expect(list()).not.toHaveAttribute("aria-busy");
  });

  it("keeps the button and the focus while more of them load", async () => {
    const held = later();
    await openAll((request) =>
      request.config?.params?.limit > 21
        ? held.arrived.then(() => answer(request))
        : answer(request),
    );
    const button = screen.getByText("Show 20 more");
    button.focus();
    fireEvent.click(button);
    await waitFor(() => expect(button).toHaveTextContent("Loading…"));
    expect(button).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(button);
    expect(rows()).toHaveLength(20);
    held.arrive();
    await waitFor(() => expect(rows()).toHaveLength(40));
    expect(button).toHaveFocus();
    expect(button).toHaveTextContent("Show 20 more");
    fireEvent.click(button);
    await waitFor(() => expect(rows()).toHaveLength(45));
    expect(button).not.toBeInTheDocument();
    expect(screen.getByText("Showing all 45 publishers.")).toHaveFocus();
  });

  it("says above the rows that they may be old", async () => {
    let fail = false;
    await openAll(
      (request) => (fail ? refuse() : answer(request)),
      [["post", `${BASE}/maker-000/verify`, {}]],
    );
    fireEvent.change(screen.getAllByLabelText("Message to the publisher")[0], {
      target: { value: "Looks fine" },
    });
    fail = true;
    fireEvent.click(screen.getAllByRole("button", { name: "Verify" })[0]);
    const old = await screen.findByText("This list may be out of date");
    expect(rows()).toHaveLength(20);
    expect(
      old.compareDocumentPosition(rows()[0]) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    fail = false;
    fireEvent.click(screen.getByText("Try again"));
    await waitFor(() =>
      expect(screen.queryByText("This list may be out of date")).toBeNull(),
    );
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
    fireEvent.change(field(), { target: { value: "nobody" } });
    await screen.findByText('No publisher matches "nobody"');
    fireEvent.change(field(), { target: { value: "maker-04" } });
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
    const note = () => screen.getAllByLabelText("Message to the publisher")[0];
    fireEvent.change(note(), { target: { value: "Looks fine" } });
    const button = screen.getByText("Show 20 more");
    button.focus();
    fireEvent.click(button);
    const again = await screen.findByText("Try again");
    expect(again).toHaveFocus();
    expect(screen.getByTestId("hub-error")).toHaveTextContent("Not now");
    expect(rows()).toHaveLength(20);
    expect(note()).toHaveValue("Looks fine");
    fail = false;
    fireEvent.click(again);
    await waitFor(() => expect(rows()).toHaveLength(40));
    expect(note()).toHaveValue("Looks fine");
    expect(button).toHaveFocus();
    expect(screen.queryByText("Try again")).toBeNull();
  });

  it("draws no more than twenty of an answer that holds everything", async () => {
    await openAll(() => all);
    expect(screen.getByText("Show 20 more")).toBeVisible();
  });
});
