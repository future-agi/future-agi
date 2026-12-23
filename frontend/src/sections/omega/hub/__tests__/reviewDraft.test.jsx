// An unsent review survives leaving the page, and a review somebody else holds
// is not decided over their head.
import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import HubReviewPage from "../HubReviewPage";
import review from "../__fixtures__/review-submission.json";
import rules from "../__fixtures__/rules.json";
import me from "../__fixtures__/me-maintainer.json";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));

const BASE = `/omega-hub/v1/review/submissions/${review.id}`;
const REASON = "The README does not name the key it needs. Please add it.";
const current = {
  ...review,
  status: "in_review",
  previousVersion: null,
  draftDisclosure: review.confirmedDisclosure,
};
const routes = (row = current, more = []) => [
  ...more,
  ["get", "/omega-hub/v1/me", me],
  ["get", "/omega-hub/v1/rules", rules],
  ["get", BASE, row],
  ["get", `${BASE}/diff`, { diff: null }],
];
const page = () =>
  renderAt(<HubReviewPage />, {
    path: "/dashboard/hub/review/:id",
    at: `/dashboard/hub/review/${review.id}`,
  });
const id = (value) => screen.getByTestId(value);
const ticks = () => screen.findAllByTestId("hub-checklist-item");
const reasonBox = () => id("hub-decision-reason-input");
const sentDecisions = () =>
  calls.filter((c) => c.path === `${BASE}/decision`).map((c) => c.data);

// Two flags answered, one line of the disclosure rewritten, two ticks, and a
// change request with a reason.
async function halfReview() {
  const boxes = await ticks();
  screen.getAllByTestId("hub-flag-ack").slice(0, 2).forEach(fireEvent.click);
  fireEvent.click(boxes[0]);
  fireEvent.click(boxes[1]);
  fireEvent.click(id("hub-disclosure-shell-edit"));
  fireEvent.change(id("hub-disclosure-shell-input"), {
    target: { value: "Runs node once, in its test." },
  });
  fireEvent.click(id("hub-decision-changes-tab"));
  fireEvent.change(reasonBox(), { target: { value: REASON } });
}
const nothingKept = async () => {
  const boxes = await ticks();
  expect(boxes.filter((box) => box.checked)).toHaveLength(0);
  expect(screen.queryByTestId("hub-review-draft")).not.toBeInTheDocument();
  expect(
    screen.queryByTestId("hub-decision-reason-input"),
  ).not.toBeInTheDocument();
};

beforeEach(() => respond(routes()));

describe("an unsent review", () => {
  it("is there again after the page was left", async () => {
    const first = page();
    await halfReview();
    first.unmount();

    page();
    const boxes = await ticks();
    expect(id("hub-review-draft")).toHaveTextContent(
      "Your unsent review is back. Last change: just now.",
    );
    expect(boxes.map((box) => box.checked).filter(Boolean)).toHaveLength(2);
    expect(boxes[0]).toBeChecked();
    const yes = screen.getAllByTestId("hub-flag-ack");
    expect(yes[0]).toBeChecked();
    expect(yes[1]).toBeChecked();
    expect(reasonBox()).toHaveValue(REASON);
    expect(id("hub-disclosure-row-shell")).toHaveTextContent(
      "Runs node once, in its test.",
    );
  });

  it("is gone once the decision is sent", async () => {
    respond(routes(current, [["post", `${BASE}/decision`, {}]]));
    const first = page();
    await halfReview();
    fireEvent.click(id("hub-decision-submit"));
    await waitFor(() => expect(sentDecisions()).toHaveLength(1));
    await waitFor(() => expect(window.localStorage).toHaveLength(0));
    first.unmount();
    page();
    await nothingKept();
  });

  it("stays when the decision fails", async () => {
    respond(
      routes(current, [
        ["post", `${BASE}/decision`, { error: { message: "Down." } }, 500],
      ]),
    );
    const first = page();
    await halfReview();
    fireEvent.click(id("hub-decision-submit"));
    await screen.findByTestId("hub-decision-error");
    first.unmount();
    page();
    await ticks();
    expect(reasonBox()).toHaveValue(REASON);
  });

  it("does not answer for a new run of the checks, or for another person", async () => {
    const first = page();
    await halfReview();
    first.unmount();

    const other = { ...me, user: { ...me.user, id: "another-person" } };
    respond([["get", "/omega-hub/v1/me", other], ...routes()]);
    const second = page();
    await nothingKept();
    second.unmount();

    respond(routes({ ...current, job: { ...review.job, id: "a-new-run" } }));
    page();
    await nothingKept();
  });

  it("drops the ticks when the rules changed since, and keeps the rest", async () => {
    const first = page();
    await halfReview();
    first.unmount();
    respond([
      ["get", "/omega-hub/v1/rules", { ...rules, version: rules.version + 1 }],
      ...routes(),
    ]);
    page();
    const boxes = await ticks();
    await waitFor(() =>
      expect(boxes.filter((box) => box.checked)).toHaveLength(0),
    );
    expect(reasonBox()).toHaveValue(REASON);
  });

  it("starts over only after asking", async () => {
    const first = page();
    await halfReview();
    first.unmount();
    page();
    await ticks();
    const back = id("hub-review-draft");
    fireEvent.click(within(back).getByRole("button", { name: "Start over" }));
    expect(reasonBox()).toHaveValue(REASON);
    fireEvent.click(await screen.findByTestId("hub-review-start-over"));
    await nothingKept();
    expect(window.localStorage).toHaveLength(0);
  });

  it("goes after two weeks", async () => {
    const first = page();
    await halfReview();
    first.unmount();
    const key = window.localStorage.key(0);
    const old = JSON.parse(window.localStorage.getItem(key));
    old.at -= 15 * 24 * 3600 * 1000;
    window.localStorage.setItem(key, JSON.stringify(old));
    window.localStorage.setItem(`${key}-of-somebody`, JSON.stringify(old));
    page();
    await nothingKept();
    expect(window.localStorage).toHaveLength(0);
  });

  it("works without browser storage", async () => {
    const full = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(() => {
        throw new Error("full");
      });
    try {
      page();
      await halfReview();
      expect(reasonBox()).toHaveValue(REASON);
    } finally {
      full.mockRestore();
    }
  });
});

describe("a review somebody else holds", () => {
  const held = {
    ...current,
    reviewer: "amir@example.com",
    reviewStartedAt: new Date().toISOString(),
  };

  it("sends no decision before Take over", async () => {
    let row = held;
    respond(
      routes(
        () => row,
        [
          [
            "post",
            `${BASE}/take-over`,
            () => {
              row = { ...held, reviewer: me.user.email };
              return {};
            },
          ],
        ],
      ),
    );
    page();
    await halfReview();
    const note = id("hub-decision-held");
    expect(note).toHaveTextContent(
      "amir@example.com is reviewing this. Take over before you decide.",
    );
    expect(id("hub-decision-submit")).toBeDisabled();
    fireEvent.click(within(note).getByRole("button", { name: "Take over" }));
    await waitFor(() => expect(id("hub-decision-submit")).toBeEnabled());
    expect(screen.queryByTestId("hub-decision-held")).not.toBeInTheDocument();
    expect(reasonBox()).toHaveValue(REASON);
    expect(sentDecisions()).toHaveLength(0);
  });

  it("shows Take over when somebody took the review in the meantime", async () => {
    let row = current;
    respond([
      ["get", BASE, () => row],
      [
        "post",
        `${BASE}/decision`,
        { error: { code: "OMEGA_HUB_REVIEW_LOCKED", message: "Held." } },
        409,
      ],
      ...routes(),
    ]);
    page();
    await halfReview();
    row = held;
    fireEvent.click(id("hub-decision-submit"));
    expect(await screen.findByTestId("hub-decision-held")).toHaveTextContent(
      "amir@example.com is reviewing this.",
    );
    expect(reasonBox()).toHaveValue(REASON);
  });

  it("is free again after two hours", async () => {
    const old = new Date(Date.now() - 3 * 3600 * 1000).toISOString();
    respond(routes({ ...held, reviewStartedAt: old }));
    page();
    await halfReview();
    expect(screen.queryByTestId("hub-decision-held")).not.toBeInTheDocument();
    expect(id("hub-decision-submit")).toBeEnabled();
  });
});
