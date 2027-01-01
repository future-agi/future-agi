import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import AdmissionBindingsEditor from "./AdmissionBindingsEditor";
import AdmissionPolicySummary from "./AdmissionPolicySummary";
import { listedKeyNames } from "./keyLabels";
import BudgetEnforcementCard from "../BudgetEnforcementCard";

// The Budgets card reads key names for its key caps.
vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [] }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useUpdateConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const NOW = new Date(2026, 11, 20, 12, 0, 0);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const KEYS = {
  status: "ready",
  keys: [
    {
      id: "key-uuid-1",
      name: "",
      status: "active",
      created_at: "2026-11-20T10:00:00",
    },
    {
      id: "key-uuid-2",
      name: "",
      status: "active",
      created_at: "2026-11-21T09:30:00",
    },
    {
      id: "key-uuid-3",
      name: "",
      status: "active",
      created_at: "2026-11-21T09:30:00",
    },
  ],
};
const REPORT = {
  required: true,
  loading: false,
  listUnavailable: false,
  unbound: KEYS.keys.map(({ id }) => ({ id })),
  uncapped: [
    { key: "key-uuid-1", agent: "a" },
    { key: "key-uuid-2", agent: "a" },
  ],
  unknownKeys: ["ghost-uuid-a", "ghost-uuid-b"],
  rolloutConflicts: [],
  needsAck: true,
  signature: "sig",
};
const DRAFT = {
  agents: [{ id: "a", limit: "5" }],
  key_ids: [],
  bindings: [],
  ack: "",
};

describe("R5b bindings editor tells unnamed keys apart", () => {
  it("does not number a repeated name into another key's literal name", () => {
    expect(
      listedKeyNames([
        { id: "a", name: "Production" },
        { id: "b", name: "Production" },
        { id: "c", name: "Production 1" },
        { id: "key-reference", name: " key-reference " },
      ]),
    ).toEqual({
      a: "Production 2",
      b: "Production 3",
      c: "Production 1",
      "key-reference": "Unnamed key",
    });
  });

  it("gives each unnamed key its own name, aria-label, warning and copy label, with no raw id and no duplicate React keys", () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const { container } = render(
      <AdmissionBindingsEditor
        draft={DRAFT}
        onChange={vi.fn()}
        report={REPORT}
        keys={KEYS}
        onReloadKeys={vi.fn()}
      />,
    );
    const list = screen.getByTestId("admission-unbound-keys");
    const binds = within(list)
      .getAllByRole("button", { name: /^Bind / })
      .map((b) => b.getAttribute("aria-label"));
    expect(new Set(binds).size).toBe(3);
    expect(binds[0]).toMatch(/^Bind Unnamed key \(created Nov 20, 10:00 AM\)$/);
    const copies = within(list)
      .getAllByRole("button", { name: /^Copy reference/ })
      .map((b) => b.getAttribute("aria-label"));
    expect(new Set(copies).size).toBe(3);
    const ack = screen.getByTestId("admission-unbound-ack").textContent;
    expect(ack).toMatch(/Unnamed key \(created Nov 20, 10:00 AM\)/);
    expect(ack).toMatch(/Unnamed key 2 \(created Nov 21, 09:30 AM\)/);
    const warns = screen.getByTestId("admission-warnings");
    expect(warns.textContent).toMatch(
      /Unnamed key \(created Nov 20, 10:00 AM\) is bound to/,
    );
    expect(warns.textContent).toMatch(
      /Unnamed key 1 \(created Nov 21, 09:30 AM\) is bound to/,
    );
    const refs = within(warns)
      .getAllByRole("button", { name: /^Copy reference for/ })
      .map((b) => b.getAttribute("aria-label"));
    expect(refs).toEqual([
      "Copy reference for API key 1",
      "Copy reference for API key 2",
    ]);
    expect(container.textContent).not.toMatch(/key-uuid|ghost-uuid/);
    expect(error.mock.calls.flat().join(" ")).not.toMatch(/same key/);
  });
});

const CAP = { limit: 5, activated_at: "2026-11-20T10:00:00" };
const CONFIG = {
  organization: "org-a",
  version: 1,
  budgets: {
    enabled: true,
    admission_caps_enabled: true,
    policy_revision: 2,
    agents: { zeta: CAP, alpha: CAP },
    key_ids: { k1: CAP },
  },
  routing: { agents: { key_bindings: { k1: "alpha", k2: "orphan" } } },
};

describe("R5b policy summary numbering and copy names", () => {
  it("names agents by their agent name, as the budgets card does", () => {
    const { container } = render(<AdmissionPolicySummary config={CONFIG} />);
    const table = screen.getByRole("table", {
      name: "Current admission policy",
    });
    const rows = within(table).getAllByRole("row").slice(1);
    // An agent's name is content, not an opaque id, so it stays visible (A6).
    expect(rows[0].textContent).toMatch(/zeta/);
    expect(rows[1].textContent).toMatch(/alpha/);
    const bindings = screen.getByRole("table", {
      name: "Current key bindings",
    });
    expect(within(bindings).getAllByRole("row")[1].textContent).toMatch(
      /alpha/,
    );
    // an agent only a binding names is named too
    expect(within(bindings).getAllByRole("row")[2].textContent).toMatch(
      /orphan/,
    );
    expect(container.textContent).not.toMatch(/Agent \d/);
    const names = within(container)
      .getAllByRole("button", { name: /^Copy reference for/ })
      .map((b) => b.getAttribute("aria-label"));
    expect(names.some((name) => /zeta|alpha|orphan/.test(name))).toBe(false);

    const card = render(
      <BudgetEnforcementCard
        gatewayId="default"
        budgets={CONFIG.budgets}
        sectionsEnforced={["budgets"]}
      />,
    );
    // The Budgets card names each agent cap by the agent name its requests
    // send, as the Runs page does.
    expect(card.container.textContent).toMatch(/Agent zeta:/);
    expect(card.container.textContent).toMatch(/Agent alpha:/);
    expect(card.container.textContent).not.toMatch(/cap \d/i);
  });
});
