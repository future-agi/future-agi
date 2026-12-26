import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { MockAgGrid, renderPage } from "../../__tests__/helpers";
import { ruleLabel } from "../../catalog/rule-model";
import TriggeredRequestsTab from "../TriggeredRequestsTab";

const { get, grid } = vi.hoisted(() => ({ get: vi.fn(), grid: {} }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get } };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("ag-grid-react", () => ({
  // eslint-disable-next-line react/prop-types -- test double of ag-grid
  AgGridReact: forwardRef(function Grid(props, _ref) {
    // eslint-disable-next-line react/prop-types
    grid.columnDefs = props.columnDefs;
    return <MockAgGrid {...props} />;
  }),
}));

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}

const log = (id, rule, action, extra = {}) => ({
  id,
  request_id: `req_${id}`,
  model: "gpt-4o",
  started_at: "2026-11-20T10:00:12Z",
  status_code: action === "blocked" ? 403 : 200,
  metadata: { guardrail_name: rule, guardrail_action: action },
  ...extra,
});

// The grader's seed: the org's custom check recorded by its id, a block
// message without a "— why" part, and logged / warned rows with no message.
const SEED = [
  log("b1", "pii-detection", "blocked", {
    error_message: "Request blocked by guardrail: pii-detection",
  }),
  log("w1", "prompt-injection", "warned"),
  log("l1", "secrets-detection", "logged"),
  log("l2", "secrets-detection", "logged", {
    guardrail_results: [
      {
        name: "secrets-detection",
        triggered: true,
        score: 0.91,
        reason: "Matched pattern in user message",
      },
    ],
  }),
];

const answer = () =>
  get.mockResolvedValue({ data: { count: SEED.length, results: SEED } });

describe("Guardrails logs: one name per rule (r11)", () => {
  beforeEach(() => {
    get.mockReset();
    setNarrow(false);
  });
  afterEach(() => {
    window.matchMedia = original;
    vi.restoreAllMocks();
  });

  it("names a custom check as the Rules tab does, from the shared helper", () => {
    expect(ruleLabel("secrets-detection")).toBe("Secrets detection");
    expect(ruleLabel("My_Check")).toBe("My check");
    expect(ruleLabel("PII-v2")).toBe("PII v2");
    expect(ruleLabel("pii-detector")).toBe("PII detection");
  });

  it("shows the human name in the Rule column, with the id as the cell tooltip", async () => {
    answer();
    renderPage(<TriggeredRequestsTab />);
    const row = await screen.findByTestId("row-l1");
    expect(within(row).getByText("Secrets detection")).toBeInTheDocument();
    const ruleCol = grid.columnDefs.find((col) => col.colId === "rule");
    expect(
      ruleCol.tooltipValueGetter({ data: { rule: "secrets-detection" } }),
    ).toBe("Rule id: secrets-detection");
  });

  it("copies the exact rule id from the Rule cell by keyboard", async () => {
    answer();
    const user = userEvent.setup();
    renderPage(<TriggeredRequestsTab />);
    const row = await screen.findByTestId("row-l1");
    expect(
      within(row).queryByText("secrets-detection"),
    ).not.toBeInTheDocument();
    const copy = within(row).getByRole("button", { name: "Copy rule ID" });
    const cell = copy.closest("td");
    cell.setAttribute("role", "gridcell");
    cell.tabIndex = -1;
    act(() => cell.focus());
    let suppressed;
    cell.addEventListener("keydown", (event) => {
      const ruleCol = grid.columnDefs.find((col) => col.colId === "rule");
      suppressed = ruleCol.suppressKeyboardEvent({ event });
    });
    await user.tab();
    expect(suppressed).toBe(true);
    expect(copy).toHaveFocus();
    await user.keyboard("{Enter}");
    await waitFor(async () =>
      expect(await navigator.clipboard.readText()).toBe("secrets-detection"),
    );
    expect(screen.getByTestId("row-l1")).toBeInTheDocument();
  });

  it("lists the custom check by name in the rule select and still filters by it", async () => {
    answer();
    const user = userEvent.setup();
    renderPage(<TriggeredRequestsTab />);
    await screen.findByTestId("row-l1");
    await user.click(screen.getByRole("combobox", { name: "Rule" }));
    const options = (await screen.findAllByRole("option")).map(
      (option) => option.textContent,
    );
    expect(options).toEqual([
      "All rules",
      "PII detection",
      "Prompt injection",
      "Secrets detection",
    ]);
    await user.click(screen.getByRole("option", { name: "Secrets detection" }));
    expect(screen.getByTestId("row-l1")).toBeInTheDocument();
    expect(screen.getByTestId("row-l2")).toBeInTheDocument();
    expect(screen.queryByTestId("row-b1")).toBeNull();
    expect(screen.queryByTestId("row-w1")).toBeNull();
  });

  it("distinguishes rule IDs that share a human name in the filter", async () => {
    const rows = [...SEED, log("alt", "secrets_detection", "logged")];
    get.mockResolvedValue({ data: { count: rows.length, results: rows } });
    const user = userEvent.setup();
    renderPage(<TriggeredRequestsTab />);
    await screen.findByTestId("row-alt");
    await user.click(screen.getByRole("combobox", { name: "Rule" }));
    expect(
      screen.getByRole("option", { name: "Secrets detection (Custom 2)" }),
    ).toBeVisible();
    await user.click(
      screen.getByRole("option", { name: "Secrets detection (Custom 1)" }),
    );
    expect(screen.getByTestId("row-alt")).toBeInTheDocument();
    expect(screen.queryByTestId("row-l1")).toBeNull();
  });

  it("reads Why from a check's stored reason and never repeats a bare block message", async () => {
    answer();
    renderPage(<TriggeredRequestsTab />);
    const logged = await screen.findByTestId("row-l2");
    expect(
      within(logged).getByText("Matched pattern in user message"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Request blocked by guardrail: pii-detection"),
    ).toBeNull();
    expect(
      within(screen.getByTestId("row-l1")).getByText("No reason recorded"),
    ).toBeInTheDocument();
    expect(within(screen.getByTestId("row-l1")).queryByText("—")).toBeNull();
  });

  it("titles cards by name and drops the Why line when there is no reason (390)", async () => {
    setNarrow(true);
    answer();
    renderPage(<TriggeredRequestsTab />);
    const cards = await screen.findAllByTestId("stacked-row-card");
    expect(cards).toHaveLength(4);
    const texts = cards.map((card) => card.textContent);
    const secretCards = cards.filter((card) =>
      within(card).queryByText("Secrets detection"),
    );
    expect(secretCards).toHaveLength(2);
    for (const card of secretCards) {
      expect(
        within(card).queryByText("secrets-detection"),
      ).not.toBeInTheDocument();
    }
    for (const card of cards) {
      expect(within(card).queryByText("—")).toBeNull();
    }
    expect(
      texts.some((t) => t.includes("Matched pattern in user message")),
    ).toBe(true);
  });

  it("copies the rule ID from the phone card without opening the request", async () => {
    setNarrow(true);
    answer();
    const user = userEvent.setup();
    renderPage(<TriggeredRequestsTab />);
    const cards = await screen.findAllByTestId("stacked-row-card");
    const card = cards.find((item) =>
      within(item).queryByText("Secrets detection"),
    );
    await user.click(
      within(card).getByRole("button", { name: "Copy rule ID" }),
    );
    await waitFor(async () =>
      expect(await navigator.clipboard.readText()).toBe("secrets-detection"),
    );
    expect(card).toBeInTheDocument();
  });

  it.each(["denied", "unavailable"])(
    "offers the selected rule reference on a phone tap when clipboard access is %s",
    async (availability) => {
      setNarrow(true);
      answer();
      const user = userEvent.setup();
      const write =
        availability === "denied"
          ? vi
              .spyOn(navigator.clipboard, "writeText")
              .mockRejectedValue(new Error("Clipboard denied"))
          : null;
      if (!write) {
        vi.spyOn(navigator, "clipboard", "get").mockReturnValue(undefined);
      }
      renderPage(<TriggeredRequestsTab />);
      const [card] = await screen.findAllByTestId("stacked-row-card");
      const contents = within(card);
      const copy = contents.getByRole("button", { name: "Copy rule ID" });
      const reference = "pii-detection";
      expect(contents.queryByDisplayValue(reference)).not.toBeInTheDocument();
      await user.pointer({ keys: "[TouchA]", target: copy });
      if (write) expect(write).toHaveBeenCalledWith(reference);

      const error = await contents.findByRole("alert");
      expect(error).toBeVisible();
      expect(error).toHaveTextContent(
        "Couldn't copy. Select the reference below and copy it.",
      );
      const fallback = contents.getByRole("textbox", { name: "Reference" });
      expect(fallback).toBeVisible();
      expect(fallback).toHaveAttribute("readonly");
      expect(fallback).toHaveValue(reference);
      expect(fallback).toHaveFocus();
      expect(fallback.selectionStart).toBe(0);
      expect(fallback.selectionEnd).toBe(reference.length);
      await user.pointer({ keys: "[TouchA]", target: fallback });
      expect(card).toBeInTheDocument();
      expect(fallback).toBeVisible();
      await user.click(
        contents.getByRole("button", { name: "Hide reference" }),
      );
      expect(fallback).not.toBeInTheDocument();
      expect(copy).toHaveFocus();
    },
  );

  it.each([false, true])(
    "shows only catalog names on five blocked requests (stacked: %s)",
    async (narrow) => {
      setNarrow(narrow);
      const blocked = Array.from({ length: 5 }, (_, i) =>
        log(`blocked-${i}`, "pii-detection", "blocked"),
      );
      const results = [
        ...blocked,
        log("warned-0", "prompt-injection", "warned"),
      ];
      get.mockResolvedValue({ data: { count: results.length, results } });
      const user = userEvent.setup();
      renderPage(<TriggeredRequestsTab />);
      await screen.findByText("6 requests matched a rule");
      await user.click(screen.getByRole("button", { name: "Blocked" }));
      expect(
        screen.getByText("5 of 6 requests that matched a rule"),
      ).toBeVisible();
      expect(screen.getAllByText("PII detection")).toHaveLength(5);
      expect(screen.queryByText("pii-detection")).not.toBeInTheDocument();
      if (narrow) {
        const cards = screen.getAllByTestId("stacked-row-card");
        expect(cards).toHaveLength(5);
        for (const card of cards) {
          expect(within(card).getByText(/\d{1,2}:\d{2}/)).toBeVisible();
        }
      }
    },
  );

  it("uses the catalog kind to distinguish a built-in rule from a custom rule", async () => {
    const rows = [...SEED, log("custom-pii", "PII_detection", "logged")];
    get.mockResolvedValue({ data: { count: rows.length, results: rows } });
    const user = userEvent.setup();
    renderPage(<TriggeredRequestsTab />);
    await screen.findByTestId("row-custom-pii");
    await user.click(screen.getByRole("combobox", { name: "Rule" }));
    expect(
      screen.getByRole("option", { name: "PII detection (Built-in)" }),
    ).toBeVisible();
    await user.click(
      screen.getByRole("option", { name: "PII detection (Custom)" }),
    );
    expect(screen.getByTestId("row-custom-pii")).toBeInTheDocument();
    expect(screen.queryByTestId("row-b1")).not.toBeInTheDocument();
  });
});
