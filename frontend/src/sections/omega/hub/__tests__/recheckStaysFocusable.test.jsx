import React from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { OMEGA_PART } from "src/sections/omega/shell/rollout";
import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";

import review from "../__fixtures__/review-submission.json";
import rules from "../__fixtures__/rules.json";
import meMaintainer from "../__fixtures__/me-maintainer.json";
import HubReviewPage from "../HubReviewPage";
import axios, { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    mode: "oss",
    isCloud: false,
    isOSS: true,
    isEE: false,
    isLoading: false,
    isSuccess: true,
    isConfirmed: true,
  }),
}));

// With no Hub checker running, "Run the checks again" cannot run, and the
// line beside it says why. A natively disabled button leaves the tab order,
// so a keyboard or screen-reader user never reached it and never heard that
// line. It now stays in the tab order, off (aria-disabled), with the line as
// its description, and a click, Enter or Space sends nothing. While a
// recheck is on its way it is off the same way, with no line (there is no
// reason to hear), so focus stays on it and a second press sends nothing
// (uploadsAnswerAndBlockedFocus.test.jsx follows the keyboard). With a
// checker running and no recheck on its way, nothing changes.

const RECHECK_LINE =
  "The checks can't run on this server because no Hub checker is running.";

const NO_CHECKER = [];
const CHECKER = [OMEGA_PART.HUB_PUBLISH];
const CAPABILITIES = "/api/capabilities/";

const REVIEW = `/omega-hub/v1/review/submissions/${review.id}`;
const RECHECK = `${REVIEW}/recheck`;

const reviewRow = (status) => ({
  ...review,
  status,
  decision: null,
  published: null,
  reviewer: null,
  reviewStartedAt: null,
  previousVersion: { version: "0.9.0" },
  draftDisclosure: review.confirmedDisclosure,
});

function serveReview(status, parts, extra = []) {
  // The first route that matches answers, so `extra` can replace one.
  respond([
    ...extra,
    ["get", CAPABILITIES, capabilitiesAnswer({ parts })],
    ["get", "/omega-hub/v1/me", meMaintainer],
    ["get", "/omega-hub/v1/rules", rules],
    ["get", REVIEW, reviewRow(status)],
    ["get", `${REVIEW}/diff`, { diff: null }],
  ]);
}

const openReview = () =>
  renderAt(<HubReviewPage />, {
    path: "/dashboard/hub/review/:id",
    at: `/dashboard/hub/review/${review.id}`,
  });

const findRecheck = () =>
  screen.findByRole("button", { name: "Run the checks again" });

const posts = () => calls.filter((call) => call.method === "post");

const NOT_REFRESHED = /^Could not refresh this submission\./;

// Long enough for a request a press would send to go out.
const settle = () => new Promise((resolve) => setTimeout(resolve, 50));

// Everything Tab could stop on, an upper bound on the page's stops.
const STOPS = "a[href], button, input, select, textarea, [tabindex]";

// Presses Tab from the top of the page, the way a keyboard user moves, until
// focus lands on `target` or every stop on the page has had its turn.
async function tabTo(user, target) {
  const stops = document.querySelectorAll(STOPS).length;
  document.activeElement?.blur();
  for (let i = 0; i < stops && document.activeElement !== target; i += 1) {
    await user.tab();
  }
}

beforeEach(() => vi.stubEnv("VITE_OMEGA_CONSOLE", "1"));
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
});

describe("Review page with no Hub checker running", () => {
  it.each(["in_review", "check_error"])(
    "keeps 'Run the checks again' in the tab order for a %s submission, says why on focus, and sends nothing",
    async (status) => {
      const user = userEvent.setup();
      serveReview(status, NO_CHECKER);
      openReview();
      expect(await screen.findByText(RECHECK_LINE)).toBeInTheDocument();
      const button = await findRecheck();
      // Off for assistive technology, but not taken out of the tab order.
      expect(button).toHaveAttribute("aria-disabled", "true");
      expect(button).not.toHaveAttribute("disabled");
      expect(button).toHaveAccessibleDescription(RECHECK_LINE);
      // A keyboard user reaches it, and hears the line as its description.
      await tabTo(user, button);
      expect(button).toHaveFocus();
      // Enter, Space and a click do nothing.
      await user.keyboard("{Enter}");
      await user.keyboard(" ");
      fireEvent.click(button);
      await settle();
      expect(posts()).toEqual([]);
      expect(button).toHaveFocus();
      expect(button).toHaveAttribute("aria-disabled", "true");
    },
  );
});

describe("Review page while the Hub checker this server is set up for is silent", () => {
  it.each([
    ["when the server does not answer for a while", 503],
    ["when a later read does not find the submission", 404],
  ])("keeps a half-written decision %s, and says so", async (_, failure) => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let down = false;
    serveReview("in_review", CHECKER, [
      [
        "get",
        REVIEW,
        () => {
          if (down) throw { statusCode: failure };
          return { ...reviewRow("in_review"), checkerRunning: false };
        },
      ],
    ]);
    openReview();
    fireEvent.click(await screen.findByTestId("hub-decision-changes-tab"));
    const text = "The README names a file that is missing.";
    fireEvent.change(await screen.findByTestId("hub-decision-reason-input"), {
      target: { value: text },
    });
    const reads = () =>
      calls.filter((c) => c.method === "get" && c.path === REVIEW).length;
    const before = reads();
    down = true;
    await act(() => vi.advanceTimersByTimeAsync(40000));
    expect(reads()).toBeGreaterThan(before);
    expect(screen.getByTestId("hub-decision-reason-input")).toHaveValue(text);
    expect(screen.getByText(NOT_REFRESHED)).toBeInTheDocument();
    down = false;
    await act(() => vi.advanceTimersByTimeAsync(40000));
    expect(screen.getByTestId("hub-decision-reason-input")).toHaveValue(text);
    expect(screen.queryByText(NOT_REFRESHED)).toBeNull();
    expect(screen.getByTestId("hub-decision-changes-tab")).toBeChecked();
  });

  it("'Run the checks again' is off, says why and sends nothing, and comes on once a checker runs", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let checkerRunning = false;
    serveReview("in_review", CHECKER, [
      ["get", REVIEW, () => ({ ...reviewRow("in_review"), checkerRunning })],
    ]);
    openReview();
    expect(await screen.findByText(RECHECK_LINE)).toBeInTheDocument();
    const button = await findRecheck();
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(RECHECK_LINE);
    fireEvent.click(button);
    await settle();
    expect(posts()).toEqual([]);
    checkerRunning = true;
    await act(() => vi.advanceTimersByTimeAsync(30000));
    await waitFor(() => expect(button).not.toHaveAttribute("aria-disabled"));
    expect(button).toBeEnabled();
    expect(screen.queryByText(RECHECK_LINE)).toBeNull();
  });

  it("goes off when the checker went silent after the page was read", async () => {
    let checkerRunning = true;
    serveReview("in_review", CHECKER, [
      ["get", REVIEW, () => ({ ...reviewRow("in_review"), checkerRunning })],
      [
        "post",
        RECHECK,
        { error: { code: "OMEGA_HUB_CHECKER_NOT_RUNNING", message: "No." } },
        503,
      ],
    ]);
    openReview();
    const button = await findRecheck();
    await waitFor(() => expect(button).toBeEnabled());
    checkerRunning = false;
    fireEvent.click(button);
    expect(await screen.findByText(RECHECK_LINE)).toBeInTheDocument();
    expect(button).toHaveAttribute("aria-disabled", "true");
  });

  it.each([
    ["in_review", true],
    ["published", false],
  ])(
    "the page of a submission that is %s reads it again on its own: %s",
    async (status, again) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      serveReview(status, CHECKER, [
        ["get", REVIEW, { ...reviewRow(status), checkerRunning: false }],
      ]);
      openReview();
      const reads = () =>
        calls.filter((c) => c.method === "get" && c.path === REVIEW).length;
      await waitFor(() => expect(reads()).toBe(1));
      await act(() => vi.advanceTimersByTimeAsync(40000));
      expect(reads() > 1).toBe(again);
    },
  );

  it("keeps a half-written decision when nothing answers as the maintainer comes back to the tab", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let down = false;
    const unless = (body) => () => {
      if (down) throw { statusCode: 503 };
      return body;
    };
    serveReview("in_review", CHECKER, [
      ["get", "/omega-hub/v1/me", unless(meMaintainer)],
      [
        "get",
        REVIEW,
        unless({ ...reviewRow("in_review"), checkerRunning: true }),
      ],
    ]);
    openReview();
    fireEvent.click(await screen.findByTestId("hub-decision-changes-tab"));
    const text = "The README names a file that is missing.";
    fireEvent.change(await screen.findByTestId("hub-decision-reason-input"), {
      target: { value: text },
    });
    await act(() => vi.advanceTimersByTimeAsync(70000));
    const asked = () =>
      calls.filter((c) => c.path === "/omega-hub/v1/me").length;
    const before = asked();
    down = true;
    await act(async () => {
      window.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(asked()).toBeGreaterThan(before);
    expect(screen.getByTestId("hub-decision-reason-input")).toHaveValue(text);
  });
});

describe("With a Hub checker running", () => {
  it("'Run the checks again' is on, has no line, and a click asks the server", async () => {
    serveReview("in_review", CHECKER, [
      ["post", RECHECK, reviewRow("received")],
    ]);
    openReview();
    const button = await findRecheck();
    await waitFor(() => expect(button).toBeEnabled());
    expect(button).not.toHaveAttribute("aria-disabled");
    expect(button).not.toHaveAttribute("aria-describedby");
    expect(screen.queryByText(RECHECK_LINE)).toBeNull();
    fireEvent.click(button);
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0].path).toBe(RECHECK);
  });

  it("is off but stays in the tab order while a recheck is on its way, with no line, and a second click sends nothing", async () => {
    serveReview("in_review", CHECKER);
    const answer = axios.post.getMockImplementation();
    // The recheck never answers, so it stays on its way.
    axios.post.mockImplementation(() => new Promise(() => {}));
    try {
      openReview();
      const button = await findRecheck();
      await waitFor(() => expect(button).toBeEnabled());
      expect(button).not.toHaveAttribute("aria-disabled");
      fireEvent.click(button);
      await waitFor(() =>
        expect(button).toHaveAttribute("aria-disabled", "true"),
      );
      expect(button).not.toHaveAttribute("disabled");
      expect(axios.post.mock.lastCall?.[0]).toBe(RECHECK);
      const sent = axios.post.mock.calls.length;
      expect(button).not.toHaveAttribute("aria-describedby");
      expect(screen.queryByText(RECHECK_LINE)).toBeNull();
      fireEvent.click(button);
      await settle();
      expect(axios.post.mock.calls).toHaveLength(sent);
    } finally {
      axios.post.mockImplementation(answer);
    }
  });
});
