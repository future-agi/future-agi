import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderPage } from "./helpers";
import FeedbackWidget from "../FeedbackWidget";

const { get, post, patch, currentUser } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  currentUser: { current: { id: "user-1", email: "alice@acme.test" } },
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({
    user: currentUser.current,
    authenticated: Boolean(currentUser.current),
  }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get, post, patch } };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const SAVED = {
  id: "fb-1",
  request_log: "log-1",
  check_name: "keyword-blocklist",
  feedback: "false_positive",
  comment: "Order email, should not block",
  created_by: "user-1",
};

// An edit used to POST a second review and the widget never loaded
// the saved one, so one reviewer's change counted twice.
describe("guardrail feedback on a matched request", () => {
  beforeEach(() => {
    get.mockReset();
    post.mockReset();
    patch.mockReset();
    post.mockResolvedValue({ data: { result: { id: "fb-2" } } });
    patch.mockResolvedValue({ data: { result: { id: "fb-1" } } });
  });

  const mockFeedbackGet = (rows) => {
    get.mockImplementation(async (_url, config) => {
      const params = config?.params || {};
      const result =
        params.mine === "true"
          ? rows.filter((row) => row.created_by === currentUser.current.id)
          : rows;
      return { data: { result } };
    });
  };

  it("loads this request's saved review and edits it in place", async () => {
    const user = userEvent.setup();
    mockFeedbackGet([SAVED]);
    renderPage(
      <FeedbackWidget requestLogId="log-1" checkName="keyword-blocklist" />,
    );
    expect(await screen.findByText(/False positive/)).toBeInTheDocument();
    const [url, config] = get.mock.calls[0];
    expect(url).toBe("/agentcc/guardrail-feedback/");
    // Only this reviewer's answer: only its author may change a review.
    expect(config.params).toEqual({
      request_log_id: "log-1",
      check_name: "keyword-blocklist",
    });

    await user.click(screen.getByRole("button", { name: "Edit" }));
    await user.click(screen.getByRole("button", { name: "Correct" }));
    await user.click(screen.getByRole("button", { name: "Save review" }));
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch.mock.calls[0][0]).toBe("/agentcc/guardrail-feedback/fb-1/");
    expect(patch.mock.calls[0][1]).toEqual({
      feedback: "correct",
      comment: "Order email, should not block",
    });
    expect(post).not.toHaveBeenCalled();
  });

  it("creates a review when there is none yet", async () => {
    const user = userEvent.setup();
    mockFeedbackGet([]);
    renderPage(
      <FeedbackWidget requestLogId="log-2" checkName="pii-detection" />,
    );
    await user.click(await screen.findByRole("button", { name: "Correct" }));
    await user.click(screen.getByRole("button", { name: "Save review" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[0][1]).toEqual({
      request_log: "log-2",
      check_name: "pii-detection",
      feedback: "correct",
      comment: "",
    });
    expect(patch).not.toHaveBeenCalled();
  });

  it("never labels a colleague's review as Your review and creates a new review instead of overwriting", async () => {
    const user = userEvent.setup();
    mockFeedbackGet([
      {
        id: "fb-colleague",
        request_log: "log-1",
        check_name: "keyword-blocklist",
        feedback: "false_positive",
        comment: "Colleague note",
        created_by: "user-2",
        created_by_email: "bob@acme.test",
      },
    ]);
    renderPage(
      <FeedbackWidget requestLogId="log-1" checkName="keyword-blocklist" />,
    );
    expect(await screen.findByText("Was this match right?")).toBeInTheDocument();
    expect(screen.queryByText("Your review")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
    expect(screen.getByTestId("team-guardrail-reviews")).toHaveTextContent(
      /Team review \(read-only\)/,
    );

    await user.click(screen.getByRole("button", { name: "Correct" }));
    await user.click(screen.getByRole("button", { name: "Save review" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(patch).not.toHaveBeenCalled();
  });

  it("shows the own review as editable and a colleague review as read-only", async () => {
    const user = userEvent.setup();
    mockFeedbackGet([
      SAVED,
      {
        id: "fb-colleague",
        request_log: "log-1",
        check_name: "keyword-blocklist",
        feedback: "false_negative",
        comment: "Colleague note",
        created_by: "user-2",
        created_by_email: "bob@acme.test",
      },
    ]);
    renderPage(
      <FeedbackWidget requestLogId="log-1" checkName="keyword-blocklist" />,
    );

    expect(await screen.findByText("Your review")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument();
    const teamReviews = screen.getByTestId("team-guardrail-reviews");
    expect(teamReviews).toHaveTextContent("False negative");
    expect(teamReviews).toHaveTextContent("Colleague note");

    await user.click(screen.getByRole("button", { name: "Edit" }));
    await user.click(screen.getByRole("button", { name: "Correct" }));
    await user.click(screen.getByRole("button", { name: "Save review" }));
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch.mock.calls[0]).toEqual([
      "/agentcc/guardrail-feedback/fb-1/",
      { feedback: "correct", comment: SAVED.comment },
    ]);
    expect(post).not.toHaveBeenCalled();
  });
});
