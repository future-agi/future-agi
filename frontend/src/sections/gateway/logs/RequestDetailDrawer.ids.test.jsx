import React from "react";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "@testing-library/react";

import {
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import RequestDetailDrawer from "./RequestDetailDrawer";

// 1122 ruling A6: a raw id is never content; it sits behind a "Copy
// reference" action. The drawer's title is a human title, the API key row is
// the key's name.

const { detail, mockEnqueueSnackbar } = vi.hoisted(() => ({
  detail: { current: null },
  mockEnqueueSnackbar: vi.fn(),
}));
vi.mock("./hooks/useRequestDetail", () => ({
  default: () => ({
    data: { result: detail.current },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));
vi.mock("../guardrails/FeedbackWidget", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));
vi.mock("../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayPageHidden: () => false,
}));

const LOG = {
  id: "log-1",
  request_id: "req_a1b2c30",
  model: "gpt-4o-mini",
  resolved_model: "gpt-4o-mini",
  provider: "openai",
  status_code: 200,
  latency_ms: 590,
  started_at: new Date(2026, 10, 24, 3, 38, 2, 579).toISOString(),
  input_tokens: 23,
  output_tokens: 50,
  total_tokens: 73,
  cost: "0.000013",
  api_key_id: "k1",
  user_id: "user-7",
  session_id: "sess-9",
  generation_id: null,
  metadata: { auth_key_name: "Production key" },
  attempts: [],
  billing: {},
  agent: {},
  routing: {},
};

const open = (log) => {
  detail.current = log;
  return render(<RequestDetailDrawer open logId={log.id} onClose={vi.fn()} />);
};

beforeEach(() => mockEnqueueSnackbar.mockReset());

describe("Request drawer: no raw ids as content", () => {
  it("titles the drawer with the model, not the request id", () => {
    open(LOG);
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByRole("heading", { level: 2 })).toHaveTextContent(
      "Request to gpt-4o-mini",
    );
    expect(dialog.textContent).not.toContain("req_a1b2c30");
  });

  it("names the resolved model when the request was routed to another", () => {
    open({ ...LOG, model: "auto", resolved_model: "gpt-4o-mini" });
    expect(screen.getByRole("heading", { level: 2 })).toHaveTextContent(
      "Request to gpt-4o-mini",
    );
  });

  it("is just Request when the log has no model", () => {
    open({ ...LOG, model: "", resolved_model: "" });
    expect(screen.getByRole("heading", { level: 2 }).textContent).toBe(
      "Request",
    );
  });

  it("shows the key's name and never the key id", () => {
    open(LOG);
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).toContain("Production key");
    expect(dialog.textContent).not.toContain("k1");
    // The link may carry the id in its href, not in its text.
    expect(
      screen.getByRole("link", { name: "All requests with this key" }),
    ).toHaveAttribute("href", "/dashboard/gateway/logs?api_key_id=k1");
  });

  it("calls an unnamed key Unnamed key", () => {
    open({ ...LOG, metadata: {} });
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).toContain("Unnamed key");
    expect(dialog.textContent).not.toContain("k1");
  });

  it("keeps the user and session ids behind Copy user and Copy session reference", async () => {
    const user = userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, "writeText");
    open(LOG);
    const dialog = screen.getByRole("dialog");
    expect(dialog.textContent).not.toContain("user-7");
    expect(dialog.textContent).not.toContain("sess-9");
    expect(
      screen.getByRole("link", { name: "All requests from this user" }),
    ).toHaveAttribute("href", "/dashboard/gateway/logs?user_id=user-7");
    expect(
      screen.getByRole("link", { name: "All requests in this session" }),
    ).toHaveAttribute("href", "/dashboard/gateway/logs?session_id=sess-9");
    await user.click(
      screen.getByRole("button", { name: "Copy user reference" }),
    );
    expect(writeText).toHaveBeenLastCalledWith("user-7");
    await user.click(
      screen.getByRole("button", { name: "Copy session reference" }),
    );
    expect(writeText).toHaveBeenLastCalledWith("sess-9");
  });

  it("shows a dash for a request with no user or session", () => {
    open({ ...LOG, user_id: "", session_id: null });
    expect(
      screen.queryByRole("button", { name: "Copy user reference" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Copy session reference" }),
    ).toBeNull();
  });

  it("has one Copy reference button that copies the request id", async () => {
    const user = userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, "writeText");
    open(LOG);
    expect(
      screen.queryByRole("button", { name: "Copy request id" }),
    ).toBeNull();
    const buttons = screen.getAllByRole("button", { name: "Copy reference" });
    expect(buttons).toHaveLength(1);
    expect(buttons[0]).toHaveTextContent("Copy reference");
    await user.click(buttons[0]);
    expect(writeText).toHaveBeenCalledWith("req_a1b2c30");
    await waitFor(() =>
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith("Reference copied", {
        variant: "success",
      }),
    );
  });

  it("offers a Request reference and a Generation reference when the generation id differs", async () => {
    const user = userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, "writeText");
    open({ ...LOG, generation_id: "gen-77" });
    await user.click(screen.getByRole("button", { name: "Copy reference" }));
    const menu = screen.getByRole("menu");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Request reference", "Generation reference"]);
    await user.click(
      within(menu).getByRole("menuitem", { name: "Generation reference" }),
    );
    expect(writeText).toHaveBeenCalledWith("gen-77");
    expect(screen.getByRole("dialog").textContent).not.toContain("gen-77");
  });
});

describe("Request drawer: no relative age and no milliseconds", () => {
  it("shows neither anywhere in the drawer, attempt rows included", () => {
    open({
      ...LOG,
      attempts: [
        {
          index: 1,
          attempt_id: "a1",
          kind: "primary",
          provider: "openai",
          model: "gpt-4o-mini",
          status_code: 200,
          outcome: "success",
          latency_ms: 590,
        },
      ],
    });
    const text = screen.getByRole("dialog").textContent;
    expect(text).not.toMatch(/\bago\b|just now/i);
    expect(text).not.toMatch(/\d{2}:\d{2}:\d{2}\.\d{3}/);
    expect(text).not.toContain("579");
  });
});

const copyFeedback = () =>
  screen.getByRole("status", { name: "Copy feedback" });

afterEach(() => vi.unstubAllGlobals());

it("reports a desktop reference copy failure after a newer link copy succeeds", async () => {
  vi.stubGlobal("innerWidth", 1440);
  const user = userEvent.setup();
  let rejectReference;
  const writeText = vi
    .spyOn(navigator.clipboard, "writeText")
    .mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          rejectReference = reject;
        }),
    )
    .mockResolvedValueOnce();
  open(LOG);
  const drawer = within(screen.getByRole("dialog"));

  await user.click(drawer.getByRole("button", { name: "Copy reference" }));
  await user.click(drawer.getByRole("button", { name: "Copy request link" }));
  expect(writeText).toHaveBeenCalledTimes(2);
  expect(mockEnqueueSnackbar).toHaveBeenNthCalledWith(
    1,
    "Request link copied",
    {
      variant: "success",
    },
  );
  await act(async () =>
    rejectReference(new Error("Clipboard permission denied")),
  );
  expect(mockEnqueueSnackbar).toHaveBeenNthCalledWith(
    2,
    "Could not copy to clipboard",
    {
      variant: "error",
    },
  );
});

describe("Phone request drawer copy feedback", () => {
  it.each([360, 390])(
    "confirms both copies beside the controls without a toast at %s",
    async (width) => {
      vi.stubGlobal("innerWidth", width);
      const user = userEvent.setup();
      const writeText = vi
        .spyOn(navigator.clipboard, "writeText")
        .mockResolvedValue();
      open(LOG);
      const drawer = within(screen.getByRole("dialog"));
      const reference = drawer.getByRole("button", { name: "Copy reference" });
      const link = drawer.getByRole("button", { name: "Copy request link" });
      const summary = within(drawer.getByRole("group", { name: "Summary" }));

      await user.click(reference);
      expect(writeText).toHaveBeenLastCalledWith(LOG.request_id);
      const feedback = drawer.getByRole("status", { name: "Copy feedback" });
      expect(feedback).toHaveTextContent("Reference copied");
      expect(feedback.parentElement).toContainElement(reference);
      expect(feedback.parentElement).toContainElement(link);

      await user.click(link);
      expect(new URL(writeText.mock.lastCall[0]).searchParams.get("log")).toBe(
        LOG.id,
      );
      expect(feedback).toHaveTextContent("Request link copied");
      expect(summary.getByText("Duration")).toBeVisible();
      expect(summary.getByText("Tokens")).toBeVisible();
      expect(mockEnqueueSnackbar).not.toHaveBeenCalled();
    },
  );

  it("keeps the latest copy feedback when the earlier copy finishes later", async () => {
    vi.stubGlobal("innerWidth", 390);
    const user = userEvent.setup();
    let finishFirst;
    vi.spyOn(navigator.clipboard, "writeText")
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishFirst = resolve;
          }),
      )
      .mockResolvedValueOnce();
    open(LOG);

    await user.click(screen.getByRole("button", { name: "Copy reference" }));
    await user.click(screen.getByRole("button", { name: "Copy request link" }));
    expect(copyFeedback()).toHaveTextContent("Request link copied");
    await act(async () => finishFirst());
    expect(copyFeedback()).toHaveTextContent("Request link copied");
    expect(mockEnqueueSnackbar).not.toHaveBeenCalled();
  });

  it("does not report a late copy completion in another request", async () => {
    vi.stubGlobal("innerWidth", 390);
    const user = userEvent.setup();
    let finish;
    vi.spyOn(navigator.clipboard, "writeText").mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    const { rerender } = open(LOG);
    await user.click(screen.getByRole("button", { name: "Copy request link" }));

    detail.current = { ...LOG, id: "log-2", request_id: "req-2" };
    rerender(<RequestDetailDrawer open logId="log-2" onClose={vi.fn()} />);
    await act(async () => finish());
    expect(screen.queryByText("Request link copied")).not.toBeInTheDocument();
    expect(mockEnqueueSnackbar).not.toHaveBeenCalled();
  });

  it("reports a rejected copy inline without implying it succeeded", async () => {
    vi.stubGlobal("innerWidth", 360);
    const user = userEvent.setup();
    vi.spyOn(navigator.clipboard, "writeText").mockRejectedValueOnce(
      new Error("Unavailable"),
    );
    open({ ...LOG, generation_id: "gen-77" });

    await user.click(screen.getByRole("button", { name: "Copy reference" }));
    await user.click(
      screen.getByRole("menuitem", { name: "Generation reference" }),
    );
    expect(copyFeedback()).toHaveTextContent("Could not copy to clipboard");
    expect(mockEnqueueSnackbar).not.toHaveBeenCalled();
  });
});
