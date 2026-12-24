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

  it("is not shown to another person", async () => {
    const first = page();
    await halfReview();
    first.unmount();

    const other = { ...me, user: { ...me.user, id: "another-person" } };
    respond([["get", "/omega-hub/v1/me", other], ...routes()]);
    page();
    await nothingKept();
  });

  it("keeps the words and drops the answers when the checks run again", async () => {
    const free = { ...current, reviewer: null, reviewStartedAt: null };
    let row = free;
    respond(routes(() => row, [["post", `${BASE}/start`, {}]]));
    page();
    await halfReview();
    fireEvent.change(id("hub-change-note-text"), {
      target: { value: "Name the key here." },
    });
    row = { ...free, job: { ...review.job, id: "a-new-run" } };
    // The page reads the submission again while the form is open.
    fireEvent.click(id("hub-start-review"));
    expect(await screen.findByTestId("hub-review-draft")).toHaveTextContent(
      "The checks ran again since",
    );
    const boxes = await ticks();
    expect(boxes.filter((box) => box.checked)).toHaveLength(0);
    expect(screen.getAllByTestId("hub-flag-ack")[0]).not.toBeChecked();
    expect(reasonBox()).toHaveValue(REASON);
    expect(id("hub-change-note-text")).toHaveValue("Name the key here.");
    expect(id("hub-disclosure-row-shell")).toHaveTextContent(
      "Runs node once, in its test.",
    );
  });

  it("does not keep a reason that was drafted from an answer to an old flag", async () => {
    const first = page();
    await ticks();
    fireEvent.click(screen.getAllByTestId("hub-flag-no")[0]);
    expect(reasonBox().value).not.toBe("");
    first.unmount();
    respond(routes({ ...current, job: { ...review.job, id: "a-new-run" } }));
    page();
    await ticks();
    expect(
      screen.queryByTestId("hub-decision-reason-input")?.value ?? "",
    ).toBe("");
  });

  it("holds a file note that is typed but not added yet", async () => {
    const first = page();
    await halfReview();
    fireEvent.change(id("hub-change-note-line"), { target: { value: "12" } });
    fireEvent.change(id("hub-change-note-text"), {
      target: { value: "Name the key here." },
    });
    first.unmount();
    page();
    await ticks();
    expect(id("hub-change-note-line")).toHaveValue("12");
    expect(id("hub-change-note-text")).toHaveValue("Name the key here.");
  });

  it("goes when somebody else decided", async () => {
    const first = page();
    await halfReview();
    first.unmount();
    expect(window.localStorage).toHaveLength(1);
    respond(routes({ ...current, status: "rejected", decision: "reject" }));
    page();
    await waitFor(() => expect(window.localStorage).toHaveLength(0));
  });

  it("is not renewed by opening the page, and a damaged one is not used", async () => {
    const first = page();
    await halfReview();
    first.unmount();
    const key = window.localStorage.key(0);
    const kept = JSON.parse(window.localStorage.getItem(key));
    const at = kept.at - 24 * 3600 * 1000;
    window.localStorage.setItem(key, JSON.stringify({ ...kept, at }));
    const second = page();
    await ticks();
    expect(id("hub-review-draft")).toBeInTheDocument();
    second.unmount();
    expect(JSON.parse(window.localStorage.getItem(key)).at).toBe(at);

    for (const damage of [{ notes: [null] }, { disclosure: { shell: 7 } }]) {
      window.localStorage.setItem(key, JSON.stringify({ ...kept, ...damage }));
      const next = page();
      await nothingKept();
      next.unmount();
    }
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

  it("sends no approval either", async () => {
    respond(routes({ ...held, flags: [], report: { steps: [] } }));
    page();
    const boxes = await ticks();
    boxes.forEach((box) => fireEvent.click(box));
    fireEvent.click(id("hub-decision-approve-tab"));
    const send = id("hub-decision-submit");
    expect(send).toHaveAccessibleDescription(/take over the review/);
    fireEvent.click(send);
    expect(sentDecisions()).toHaveLength(0);
  });

  it("offers Take over on the server's word when this computer's clock is ahead", async () => {
    const early = new Date(Date.now() - 121 * 60 * 1000).toISOString();
    const locked = { error: { code: "OMEGA_HUB_REVIEW_LOCKED", message: "Held." } };
    respond(
      routes({ ...held, reviewStartedAt: early }, [
        ["post", `${BASE}/decision`, locked, 409],
        ["post", `${BASE}/start`, locked, 409],
      ]),
    );
    page();
    await halfReview();
    expect(id("hub-start-review")).toHaveTextContent("Start review");
    fireEvent.click(id("hub-start-review"));
    await waitFor(() =>
      expect(id("hub-start-review")).toHaveTextContent("Take over"),
    );
    expect(screen.queryByTestId("hub-decision-held")).toBeNull();
    fireEvent.click(id("hub-decision-reject-tab"));
    fireEvent.click(id("hub-decision-submit"));
    const box = await screen.findByRole("dialog");
    fireEvent.click(within(box).getByRole("button", { name: /^Reject/ }));
    // The box in front of the card closes, so Take over can be reached.
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const note = await screen.findByTestId("hub-decision-held");
    expect(
      within(note).getByRole("button", { name: "Take over" }),
    ).toBeEnabled();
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
