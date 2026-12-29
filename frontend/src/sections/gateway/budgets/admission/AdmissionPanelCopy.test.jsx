import React from "react";
import Typography from "@mui/material/Typography";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";

import { faTestTheme } from "../../__tests__/faTheme";
import BudgetsConfigTab from "../../settings/BudgetsConfigTab";
import AdmissionCapEditor from "./AdmissionCapEditor";
import AdmissionPolicySummary from "./AdmissionPolicySummary";
import { CAPS_OFF_MESSAGE } from "./capsWording";

// Unless a test selects an organization, the panel issues no reads.
const context = vi.hoisted(() => ({ organizationId: null }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: context.organizationId }),
}));

afterEach(() => {
  context.organizationId = null;
  vi.restoreAllMocks();
});
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

const AUTHOR = "3f2c9a4e-7b1d-4c8e-9a05-6d2e1f0b7c3a";
const cap = (limit) => ({
  limit,
  period: "daily",
  activated_at: "2026-10-27T12:00:00Z",
});

// Agent caps on with no key bound to an agent, a key cap and a per-run
// ceiling: every block of the summary's copy is shown.
const ACTIVE = {
  organization: "org-a",
  version: 4,
  created_by: AUTHOR,
  budgets: {
    enabled: true,
    admission_caps_enabled: true,
    policy_revision: 7,
    agents: { worker: cap(5) },
    key_ids: { key_a1: cap(2) },
  },
  routing: { agents: { max_run_usd: 3 } },
};

const EMPTY = {
  organization: "org-a",
  version: 1,
  budgets: { enabled: true, admission_caps_enabled: false, policy_revision: 1 },
  routing: {},
};

const CODES = /\b(402|429)\b|call_cap_unenforceable|agent_budget_exhausted/;

const theme = faTestTheme("light");

function fontSizeLike(variant, heading) {
  render(
    <Typography variant={variant} data-testid={`${variant}-reference`}>
      Reference
    </Typography>,
    { theme },
  );
  const size = window.getComputedStyle(heading).fontSize;
  expect(size).not.toBe("18px");
  expect(size).toBe(
    window.getComputedStyle(screen.getByTestId(`${variant}-reference`))
      .fontSize,
  );
}

describe("Admission cap panel copy", () => {
  // The Budgets tab's section headings use the m3 section heading.
  it("titles the panel with the theme's m3 variant, not a fixed size", () => {
    render(<AdmissionCapEditor gatewayId="gw-1" />, { theme });
    fontSizeLike(
      "m3",
      screen.getByRole("heading", {
        level: 3,
        name: "Admission cap activation",
      }),
    );
  });

  it("titles the Budgets page with the same theme variant", () => {
    render(
      <BudgetsConfigTab
        budgets={{}}
        costTracking={{}}
        onBudgetsChange={vi.fn()}
        onCostTrackingChange={vi.fn()}
      />,
      { theme },
    );
    fontSizeLike(
      "m3",
      screen.getByRole("heading", {
        level: 3,
        name: "Budgets and cost tracking",
      }),
    );
  });

  it("says in plain words what the panel shows, pointing only to a note that exists", () => {
    render(<AdmissionCapEditor gatewayId="gw-1" />, { theme });
    expect(
      screen.getByText("Review this organization's admission caps."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(
        /control-plane|request walk|enforcement notice above/i,
      ),
    ).toBeNull();
  });

  it("says the policy's notes in plain sentences, with no status codes or error slugs", async () => {
    render(<AdmissionPolicySummary config={ACTIVE} />, { theme });
    const summary = screen.getByTestId("admission-policy-current");
    expect(summary.textContent).not.toMatch(CODES);
    expect(within(summary).queryAllByTestId("admission-code")).toHaveLength(0);
    expect(summary).toHaveTextContent("count synchronous model spend");
    await userEvent.hover(
      within(summary).getByRole("button", { name: "About daily caps" }),
    );
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "key-to-agent links saved on the server, not an agent name the caller sends",
    );
    await userEvent.unhover(
      within(summary).getByRole("button", { name: "About daily caps" }),
    );
    await userEvent.hover(
      within(summary).getByRole("button", {
        name: "About the per-run ceiling",
      }),
    );
    await waitFor(() =>
      expect(screen.getByRole("tooltip")).toHaveTextContent(
        "Existing runs keep their stored limit; lowering a ceiling can limit them further.",
      ),
    );
  });

  it("says in plain words that unbound agent caps refuse every execution key", () => {
    render(<AdmissionPolicySummary config={ACTIVE} />, { theme });
    const alert = screen.getByTestId("admission-bindings-missing");
    expect(alert).toHaveTextContent(
      "Agent caps are on, but no API key is linked to an agent, so the gateway refuses requests from every execution key.",
    );
    expect(alert.textContent).not.toMatch(CODES);
  });

  it.each([
    ["connection failure", { code: "ERR_NETWORK" }, true],
    ["authorization failure", { statusCode: 403 }, false],
  ])(
    "handles a %s after a ledger refusal without retrying the write",
    async (_failure, followUpError, showDraft) => {
      context.organizationId = EMPTY.organization;
      let refused = false;
      vi.spyOn(axios, "get").mockImplementation(async (url) => {
        if (url === endpoints.gateway.apiKeys)
          return { data: { status: true, result: [] } };
        if (refused) throw followUpError;
        return {
          data: { status: true, result: EMPTY, admission_cap_ledger: "ready" },
        };
      });
      const post = vi.spyOn(axios, "post").mockImplementation(async () => {
        refused = true;
        throw { code: "admission_cap_ledger_unavailable" };
      });
      render(
        <QueryClientProvider client={new QueryClient()}>
          <AdmissionCapEditor gatewayId="gw-1" />
        </QueryClientProvider>,
        { theme },
      );
      fireEvent.click(await screen.findByTestId("admission-edit"));
      fireEvent.change(screen.getByLabelText("Per-run ceiling (USD)"), {
        target: { value: "2.5" },
      });
      const activate = screen.getByRole("button", { name: "Activate draft" });
      await waitFor(() => expect(activate).toBeEnabled());
      fireEvent.click(activate);

      if (showDraft) {
        expect(await screen.findByText(CAPS_OFF_MESSAGE)).toBeInTheDocument();
        expect(screen.getByLabelText("Per-run ceiling (USD)")).toHaveValue(2.5);
        const restoredActivate = screen.getByRole("button", {
          name: "Activate draft",
        });
        expect(restoredActivate).toBeDisabled();
        fireEvent.click(restoredActivate);
      } else {
        expect(
          await screen.findByTestId("admission-denied"),
        ).toBeInTheDocument();
        expect(screen.queryByTestId("admission-draft")).not.toBeInTheDocument();
        expect(screen.queryByText(CAPS_OFF_MESSAGE)).not.toBeInTheDocument();
      }
      expect(post).toHaveBeenCalledTimes(1);
    },
  );

  it("names who last changed the config without a raw user id in the text", () => {
    render(<AdmissionPolicySummary config={ACTIVE} />, { theme });
    expect(screen.getByText(/^Last config change: saved by/)).toHaveTextContent(
      "Last config change: saved by a member of this organization. This is who saved the config, not necessarily who turned the caps on.",
    );
    expect(
      screen.getByTestId("admission-policy-current").textContent,
    ).not.toContain(AUTHOR);
  });

  it("shows the author's user id on hover", async () => {
    const user = userEvent.setup();
    render(<AdmissionPolicySummary config={ACTIVE} />, { theme });
    await user.hover(screen.getByTestId("admission-config-author"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      `User ID ${AUTHOR}`,
    );
  });

  it("shows the author's user id on keyboard focus too", async () => {
    const user = userEvent.setup();
    render(<AdmissionPolicySummary config={ACTIVE} />, { theme });
    const author = screen.getByTestId("admission-config-author");
    expect(author).toHaveAttribute("tabindex", "0");
    for (let i = 0; i < 10 && document.activeElement !== author; i += 1) {
      await user.tab();
    }
    expect(author).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      `User ID ${AUTHOR}`,
    );
  });

  it("shows a compact empty state that says who can add caps and how", () => {
    render(<AdmissionPolicySummary config={EMPTY} />, { theme });
    const summary = screen.getByTestId("admission-policy-current");
    expect(
      within(summary).getByText("No admission caps configured"),
    ).toBeInTheDocument();
    expect(
      within(summary).getByText(
        "An Owner or Admin can set daily agent or key caps, or a per-run ceiling.",
      ),
    ).toBeInTheDocument();
  });
});
