import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import ConfigHistoryDrawer from "./ConfigHistoryDrawer";

// On a phone the per-version View and Activate controls are 44px touch
// targets; from sm up they keep their compact size.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const { history } = vi.hoisted(() => ({
  history: { current: { data: [], isLoading: false } },
}));
vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfigHistory: () => history.current,
  useActivateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    gateway: {
      orgConfig: { diff: (id) => `/agentcc/org-configs/${id}/diff/` },
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

function allRules() {
  return Array.from(document.styleSheets).flatMap((sheet) =>
    Array.from(sheet.cssRules),
  );
}

// jsdom cannot parse some global selectors (::backdrop); they never match.
function matches(element, selector) {
  try {
    return element.matches(selector);
  } catch {
    return false;
  }
}

function ownMinHeights(element, { narrow }) {
  return allRules()
    .flatMap((rule) => {
      if (rule.media) {
        const isNarrow = /max-width/.test(rule.media.mediaText);
        return isNarrow === narrow ? Array.from(rule.cssRules) : [];
      }
      return narrow ? [] : [rule];
    })
    .filter((rule) => rule.selectorText && matches(element, rule.selectorText))
    .map((rule) => rule.style.getPropertyValue("min-height"))
    .filter(Boolean);
}

let client;
beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  history.current = {
    data: [
      { id: "a", version: 2, is_active: true },
      { id: "b", version: 1, is_active: false },
    ],
    isLoading: false,
  };
});

describe("config history version controls on a phone", () => {
  it("are 44px tall touch targets below sm and keep their size from sm up", () => {
    render(
      <QueryClientProvider client={client}>
        <ConfigHistoryDrawer open onClose={vi.fn()} />
      </QueryClientProvider>,
    );
    const controls = [
      ...screen.getAllByRole("button", { name: "View" }),
      screen.getByRole("button", { name: "Activate" }),
    ];
    expect(controls).toHaveLength(3);
    for (const control of controls) {
      expect(ownMinHeights(control, { narrow: true })).toContain("44px");
      expect(ownMinHeights(control, { narrow: false })).not.toContain("44px");
    }
  });
});
