import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const h = vi.hoisted(() => ({
  suggest: vi.fn(),
  preview: vi.fn(),
  history: null,
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "u1" } }),
}));
vi.mock("../customizeApi", () => ({
  suggestSplit: (...args) => h.suggest(...args),
  previewOwnTopic: (...args) => h.preview(...args),
  useEditHistory: () => h.history,
}));

import SplitDrawer from "../SplitDrawer";
import AddTopicDrawer from "../AddTopicDrawer";
import TopicHistory from "../TopicHistory";

const theme = createTheme({ palette: palette("light"), typography });
const UNITS = { one: "session", many: "sessions" };
const wrap = (node) =>
  render(<ThemeProvider theme={theme}>{node}</ThemeProvider>);
const counts = (resolved, unresolved) => ({
  resolved,
  partial: 0,
  escalated: 0,
  unresolved,
  unclear: 0,
});

beforeEach(() => {
  vi.clearAllMocks();
});

describe("Split with AI", () => {
  const TOPIC = { id: "t1", name: "Billing", sessions: 120 };
  it("shows the suggested topics with their share, and accepts the split", async () => {
    h.suggest.mockResolvedValue({
      suggestions: [
        {
          name: "Invoices",
          sessions: 80,
          share: 0.67,
          outcomes: counts(70, 10),
          unit_ids_sample: ["u1", "u2"],
        },
        {
          name: "Refunds",
          sessions: 40,
          share: 0.33,
          outcomes: counts(20, 20),
          unit_ids_sample: ["u3"],
        },
      ],
      total: 300,
    });
    const onSplit = vi.fn().mockResolvedValue({ edit_id: "e1" });
    const onClose = vi.fn();
    wrap(
      <SplitDrawer
        projectId="p1"
        topic={TOPIC}
        lensName="What users want"
        units={UNITS}
        onSplit={onSplit}
        onClose={onClose}
      />,
    );
    expect(
      screen.getByRole("dialog", { name: "Split “Billing”" }),
    ).toBeVisible();
    expect(await screen.findByText("Suggested: 2 topics")).toBeVisible();
    expect(h.suggest).toHaveBeenCalledWith({ projectId: "p1", topicId: "t1" });
    expect(screen.getByText("80 · 67%")).toBeVisible();
    // The counts are of the last 30 days, not the page's window, and so is
    // the heading's count (300, not the page's 120).
    expect(screen.getByText("Last 30 days")).toBeVisible();
    expect(
      screen.getByText("What users want · 300 sessions in 30 days"),
    ).toBeVisible();
    expect(screen.queryByText("What users want · 120 sessions")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Accept split" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(onSplit).toHaveBeenCalledWith([
      { name: "Invoices", unit_ids: ["u1", "u2"] },
      { name: "Refunds", unit_ids: ["u3"] },
    ]);
  });

  it("says why there is no suggestion, with a retry", async () => {
    h.suggest.mockRejectedValueOnce({
      statusCode: 429,
      message: "Too many split requests this hour. Try again later.",
    });
    h.suggest.mockResolvedValueOnce({ suggestions: [] });
    wrap(
      <SplitDrawer
        projectId="p1"
        topic={TOPIC}
        lensName="What users want"
        units={UNITS}
        onSplit={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    expect(
      await screen.findByText(
        "Too many split requests this hour. Try again later.",
      ),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Accept split" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(
      await screen.findByText("Topics found no clear way to split this topic."),
    ).toBeVisible();
  });
});

describe("Add your own topic", () => {
  it("previews the sessions a name would match, then adds the topic", async () => {
    h.preview.mockResolvedValue({
      weekly_matches: 214,
      daily: [
        { date: "2026-12-01", sessions: 20 },
        { date: "2026-12-02", sessions: 31 },
      ],
      sorted_today: [
        { topic_id: "a", name: "Billing", sessions: 150 },
        { topic_id: null, name: "Other", sessions: 64 },
      ],
      examples: [
        {
          unit_id: "s1",
          excerpt: "Can you match this price?",
          from_topic: { id: "a", name: "Billing" },
        },
      ],
    });
    const onAdd = vi.fn().mockResolvedValue({ edit_id: "e1" });
    const onClose = vi.fn();
    wrap(
      <AddTopicDrawer
        projectId="p1"
        lens={{ id: "want", name: "What users want" }}
        units={UNITS}
        onAdd={onAdd}
        onClose={onClose}
      />,
    );
    expect(screen.getByText("Type a name to preview")).toBeVisible();
    expect(screen.getByRole("button", { name: "Add topic" })).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), {
      target: { value: "Price match" },
    });
    fireEvent.change(
      screen.getByRole("textbox", { name: "Example phrase 1" }),
      { target: { value: "Do you price match?" } },
    );
    expect(await screen.findByText("214", {}, { timeout: 3000 })).toBeVisible();
    expect(h.preview).toHaveBeenCalledTimes(1);
    expect(h.preview.mock.calls[0][0]).toEqual({
      project_id: "p1",
      lens: "want",
      name: "Price match",
      description: "",
      examples: ["Do you price match?"],
    });
    expect(
      screen.getByText("sessions a week match by wording alone"),
    ).toBeVisible();
    expect(screen.getByText("Sorted today in")).toBeVisible();
    expect(screen.getByText("now in Billing")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Add topic" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(onAdd).toHaveBeenCalledWith({
      name: "Price match",
      description: "",
      examples: ["Do you price match?"],
    });
  });

  it("says that a topic no wording matches can still find sessions", async () => {
    h.preview.mockResolvedValue({
      weekly_matches: 0,
      daily: [{ date: "2026-12-01", sessions: 0 }],
      sorted_today: [],
      examples: [],
    });
    wrap(
      <AddTopicDrawer
        projectId="p1"
        lens={{ id: "want", name: "What users want" }}
        units={UNITS}
        onAdd={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), {
      target: { value: "Gift cards" },
    });
    expect(await screen.findByText("0", {}, { timeout: 3000 })).toBeVisible();
    expect(
      screen.getByText(
        "Adding the topic compares the sessions of the last 30 days with its name and description, and can find many more.",
      ),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Add topic" })).toBeEnabled();
  });

  it("promises no more than the preview counts without a model", async () => {
    h.preview.mockResolvedValue({ weekly_matches: 0, daily: [] });
    wrap(
      <AddTopicDrawer
        projectId="p1"
        lens={{ id: "want", name: "What users want" }}
        units={UNITS}
        basic
        onAdd={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), {
      target: { value: "Gift cards" },
    });
    expect(
      await screen.findByText(
        "This project is read without a model: adding the topic matches the sessions of the last 30 days by wording too.",
        {},
        { timeout: 3000 },
      ),
    ).toBeVisible();
    expect(screen.queryByText(/can find many more/)).toBeNull();
  });
});

describe("Topic list history", () => {
  it("lists each version with who made it, and marks the current one", () => {
    h.history = {
      isLoading: false,
      data: {
        version: 2,
        edits: [
          {
            id: "e2",
            op: "rename",
            payload: { from: "Refund", name: "Refunds" },
            actor: { id: "u1", name: "Priya" },
            at: "2026-12-10T10:00:00Z",
            taxonomy_version: 2,
          },
          {
            id: "e1",
            op: "hide",
            payload: { topic_ids: ["t"], names: { t: "Test messages" } },
            actor: { id: "u2", name: "Alex" },
            at: "2026-12-09T10:00:00Z",
            taxonomy_version: 1,
          },
        ],
      },
    };
    wrap(
      <TopicHistory
        projectId="p1"
        lens={{ id: "want", name: "What users want" }}
        onClose={vi.fn()}
      />,
    );
    expect(
      screen.getByRole("dialog", {
        name: "Topic list history · What users want",
      }),
    ).toBeVisible();
    expect(screen.getByText("Version 2")).toBeVisible();
    expect(screen.getByText("Current")).toBeVisible();
    expect(screen.getByText("Renamed “Refund” to “Refunds”")).toBeVisible();
    expect(screen.getByText("Hid “Test messages”")).toBeVisible();
    expect(screen.getByText(/· You$/)).toBeVisible();
    expect(screen.getByText(/· Alex$/)).toBeVisible();
    expect(
      screen.getByText(
        "Your renames, merges and splits are never undone by the nightly run.",
      ),
    ).toBeVisible();
  });
});
