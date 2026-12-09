import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { MockAgGrid, renderPage } from "./__tests__/helpers";
import { CATALOG } from "./catalog";
import RuleDrawer from "./rules/RuleDrawer";
import StoredRuleDrawer from "./rules/StoredRuleDrawer";
import GuardrailAnalyticsTab from "./GuardrailAnalyticsTab";
import FeedbackSummaryCard from "./FeedbackSummaryCard";
import GuardrailTestTab from "./test/GuardrailTestTab";

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get, post } };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("react-apexcharts", () => ({ default: () => <div /> }));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function Grid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));
vi.mock("./hooks/useGuardrailsOff", () => ({
  useGuardrailsOff: () => false,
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

beforeEach(() => {
  get.mockReset();
  post.mockReset();
});
afterEach(() => {
  window.matchMedia = original;
});

const TITLE_CASE = /^(?=.*[a-z])(?:\S+\s+)*[A-Z][a-z]+\s+[A-Z][a-z]+/;

describe("guardrails r5: sentence case check names", () => {
  it("built-in check labels are sentence case", () => {
    const labels = CATALOG.map((c) => c.label);
    expect(labels).toContain("Secret detection");
    expect(labels).toContain("Prompt injection");
    expect(labels).toContain("System prompt protection");
    expect(labels).toContain("PII detection");
    expect(labels).toContain("Tool permissions");
    expect(labels).toContain("MCP security");
  });

  it("no catalog check or field label has a second capitalised common word", () => {
    const brand =
      /^(Future AGI|Llama|Azure|AWS|Presidio|Lakera|Hidden|Aporia|Pangea|Dynamo|Enkrypt|IBM|GraySwan|Lasso|CrowdStrike|Zscaler)/;
    const bad = [];
    CATALOG.forEach((c) => {
      if (!brand.test(c.label) && TITLE_CASE.test(c.label)) bad.push(c.label);
      (c.fields || []).forEach((f) => {
        if (
          /^[A-Z][a-z]+ [A-Z][a-z]+/.test(f.label) &&
          !/ URL| ID/.test(f.label)
        )
          bad.push(`${c.label}: ${f.label}`);
      });
    });
    expect(bad).toEqual([]);
  });
});

describe("guardrails r5: remove confirms (D4)", () => {
  it("removing a rule opens a dialog with a title, consequence, Cancel and a filled Remove rule", async () => {
    const user = userEvent.setup();
    const onRemove = vi.fn().mockResolvedValue({});
    const meta = CATALOG.find((c) => c.name === "pii-detection");
    renderPage(
      <RuleDrawer
        open
        meta={meta}
        row={{ id: "pii-detection", label: "PII detection", check: {} }}
        onClose={() => {}}
        onSave={() => {}}
        onRemove={onRemove}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Remove" }));
    const dialog = await screen.findByRole("dialog", { name: "Remove rule?" });
    expect(within(dialog).getByText(/stop being checked/)).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "Cancel" }),
    ).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Keep" })).toBeNull();
    await user.click(
      within(dialog).getByRole("button", { name: "Remove rule" }),
    );
    await waitFor(() => expect(onRemove).toHaveBeenCalled());
  });

  it("a stored check's remove dialog names the verb, has a consequence line and an X", async () => {
    const user = userEvent.setup();
    renderPage(
      <StoredRuleDrawer
        open
        row={{
          id: "pii-detection",
          label: "PII detection",
          enabled: true,
          check: {},
        }}
        meta={{}}
        canEdit
        enforced
        onClose={() => {}}
        onTurnOff={vi.fn()}
        onRemove={vi.fn()}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Remove" }));
    const dialog = await screen.findByRole("dialog", { name: "Remove check?" });
    expect(
      within(dialog).getByText(/no longer run this check/),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "Remove check" }),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: /close/i }),
    ).toBeInTheDocument();
  });
});

describe("guardrails r5: phone loading shows card skeletons, not a table", () => {
  it("Analytics rules and Feedback show a cards skeleton while loading", async () => {
    setNarrow(true);
    get.mockImplementation(() => new Promise(() => {}));
    renderPage(<GuardrailAnalyticsTab gatewayId="gw-1" />);
    expect(
      (await screen.findAllByTestId("stacked-cards-skeleton")).length,
    ).toBeGreaterThan(0);
    expect(screen.queryByTestId("ag-grid")).toBeNull();
  });

  it("Feedback summary shows a cards skeleton while loading", async () => {
    setNarrow(true);
    get.mockImplementation(() => new Promise(() => {}));
    renderPage(<FeedbackSummaryCard />);
    expect(
      await screen.findByTestId("stacked-cards-skeleton"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("ag-grid")).toBeNull();
  });
});

describe("guardrails r5: Recent tests are stacked cards on a phone", () => {
  it.each([
    [true, false],
    [false, true],
  ])("narrow=%s cards, grid=%s", async (narrow, grid) => {
    setNarrow(narrow);
    get.mockImplementation((url) =>
      url.endsWith("/providers/")
        ? Promise.resolve({
            data: {
              result: {
                providers: [
                  { id: "team-openai", models: ["gpt-4o-mini"], pushed: true },
                ],
              },
            },
          })
        : Promise.resolve({
            data: { result: { guardrail_pipeline: { enabled: true } } },
          }),
    );
    post.mockResolvedValue({
      data: {
        result: {
          status_code: 200,
          body: { choices: [{ message: { content: "Paris." } }] },
          guardrail_headers: {},
          model: "gpt-4o-mini",
          blocked: false,
          warned: false,
          guardrail_action: null,
          triggered_checks: [],
        },
      },
    });
    const user = userEvent.setup();
    renderPage(<GuardrailTestTab gatewayId="gw-1" />);
    await user.type(screen.getByLabelText(/^Prompt/), "What is the capital?");
    const select = await screen.findByRole("combobox", { name: /^Model/ });
    await waitFor(() =>
      expect(select).not.toHaveAttribute("aria-disabled", "true"),
    );
    await user.click(select);
    await user.click(
      await screen.findByRole("option", {
        name: "team-openai/gpt-4o-mini",
        exact: true,
      }),
    );
    await user.click(screen.getByRole("button", { name: "Run test" }));
    const region = await screen.findByRole("region", { name: "Recent tests" });
    if (grid) {
      expect(within(region).getByTestId("ag-grid")).toBeInTheDocument();
    } else {
      const list = within(region).getByRole("list", { name: "Recent tests" });
      expect(
        within(list).getByText("What is the capital?"),
      ).toBeInTheDocument();
      expect(within(region).queryByTestId("ag-grid")).toBeNull();
    }
  });
});
