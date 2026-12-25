// Small things that sent a person the wrong way: an empty tab, a list with a
// chosen order, a picture that is too large, and a decision without a word.
import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import meMaintainer from "../__fixtures__/me-maintainer.json";
import meUser from "../__fixtures__/me-user.json";
import official from "../__fixtures__/entry-official.json";
import { PublisherProfile } from "../components/PublisherSettings";
import HubBrowsePage from "../HubBrowsePage";
import HubPublishersPage from "../HubPublishersPage";
import HubReviewQueuePage from "../HubReviewQueuePage";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));
vi.mock("src/config-global", () => ({ HOST_API: "http://localhost:8000" }));

const none = { count: 0, results: [] };

describe("an empty tab of the publishers", () => {
  it.each([
    ["verified", "No publisher is “Verified publisher”"],
    ["nonsense", "No publisher fits this filter"],
  ])("%s says so and leads back to all", async (tier, title) => {
    respond([["get", "/omega-hub/v1/publishers", none]]);
    renderAt(<HubPublishersPage />, { at: `/dashboard/hub/publishers?tier=${tier}` });
    expect(await screen.findByText(title)).toBeInTheDocument();
    expect(screen.queryByText("No publishers yet")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show all publishers" }));
    expect(screen.getByTestId("location")).toHaveTextContent(/publishers$/);
    expect(await screen.findByText("No publishers yet")).toBeInTheDocument();
  });
});

describe("the list on the home", () => {
  const card = (name, likes) => ({
    ...structuredClone(official),
    ref: `future-agi/${name}`,
    name,
    title: name,
    likes,
  });
  const rows = [card("first-agent", 3), card("tide-times", 2)];
  const kinds = { agent: 2, team: 0, app: 0, workflow: 0, mcp: 0, skill: 0, plugin: 0 };
  const open = async (at) => {
    respond([
      ["get", "/omega-hub/v1/entries", { count: 2, results: rows, facets: { kinds }, sort: "likes" }],
      ["get", "/omega-hub/v1/entries/future-agi/first-agent", rows[0]],
      ["get", "/omega-hub/v1/picks", []],
      ["get", "/omega-hub/v1/me", meUser],
      ["get", "/omega-hub/v1/tags", []],
    ]);
    renderAt(<HubBrowsePage />, { at });
    await screen.findByTestId("hub-try-one");
  };
  const cards = () =>
    screen.getAllByTestId("hub-entry-card").map((node) => node.textContent);

  it("holds every entry once somebody chose an order", async () => {
    await open("/dashboard/hub?sort=likes");
    await waitFor(() => expect(cards()).toHaveLength(2));
    expect(cards()[0]).toContain("first-agent");
    expect(screen.getByRole("heading", { name: "All entries" })).toBeInTheDocument();
  });

  it("is called More entries when one stands above it", async () => {
    await open("/dashboard/hub");
    await waitFor(() => expect(cards()).toHaveLength(1));
    expect(screen.getByRole("heading", { name: "More entries" })).toBeInTheDocument();
  });
});

describe("the publisher's picture", () => {
  it("is not sent when it is too large, and says both sizes", async () => {
    respond([["get", "/omega-hub/v1/me", meUser]]);
    renderAt(
      <PublisherProfile
        publisher={{ handle: "a", displayName: "A", tier: "community", kind: "user", entryCount: 0 }}
      />,
    );
    const file = new File([new Uint8Array(300 * 1024)], "a.png", { type: "image/png" });
    fireEvent.change(document.querySelector('input[type="file"]'), {
      target: { files: [file] },
    });
    expect(
      await screen.findByText(/^This picture is .*; the limit is .*\. Choose a smaller one\.$/),
    ).toBeInTheDocument();
    expect(calls.filter(({ method }) => method === "post")).toHaveLength(0);
    // With nothing on the Hub yet there is no badge.
    expect(screen.queryByText("Community reviewed")).toBeNull();
  });
});

describe("the review queue after a decision", () => {
  it.each([
    ["approve", "Approved and published: a/b@1.0.0."],
    ["request_changes", "Changes requested: a/b@1.0.0."],
    [undefined, "Decided: a/b@1.0.0."],
  ])("%s", async (decision, text) => {
    respond([
      ["get", "/omega-hub/v1/me", meMaintainer],
      ["get", /^\/omega-hub\/v1\/review\/queue/, none],
    ]);
    renderAt(<HubReviewQueuePage />, {
      at: { pathname: "/dashboard/hub/review", state: { decided: "a/b@1.0.0", decision } },
    });
    expect(await screen.findByTestId("hub-review-decided")).toHaveTextContent(text);
  });
});
