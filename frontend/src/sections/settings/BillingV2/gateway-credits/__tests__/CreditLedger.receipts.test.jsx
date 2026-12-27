import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";

import CreditLedger from "../CreditLedger";

const api = vi.hoisted(() => ({ entries: [], invoices: null, asked: 0 }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  const { gateway, settings } = actual.endpoints;
  return {
    ...actual,
    default: {
      ...actual.default,
      get: async (url) => {
        if (url === gateway.managedCreditEntries) {
          return {
            data: { result: { entries: api.entries, next_cursor: null } },
          };
        }
        if (url === settings.v2.invoices) {
          api.asked += 1;
          if (!api.invoices) throw new Error("not answered");
          return { data: { result: { invoices: api.invoices } } };
        }
        throw new Error(`unmocked GET ${url}`);
      },
    },
  };
});

const entry = (id, kind, more) => ({
  id,
  kind,
  occurred_at: "2026-12-20T10:10:05Z",
  amount_usd: "25.00",
  request_id: "",
  model: "",
  provider: "",
  payment_id: "",
  ...more,
});
const payment = (number, more) => ({
  id: `ch_${number}`,
  kind: "credits",
  payment_id: `pi_${number}`,
  receipt_url: `https://pay.stripe.example/receipts/${number}`,
  ...more,
});

function show() {
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <CreditLedger />
    </QueryClientProvider>,
  );
}
const reference = (row) =>
  screen.getAllByRole("row")[row].querySelector('td[data-col="request_id"]');

beforeEach(() => {
  api.entries = [];
  api.invoices = [];
  api.asked = 0;
});

describe("Credit ledger, the receipt of a top-up", () => {
  it("leads each top-up to the receipt of its own payment", async () => {
    api.entries = [
      entry("e1", "topup", { payment_id: "pi_1" }),
      entry("e2", "topup", { payment_id: "pi_2" }),
    ];
    api.invoices = [payment(2), payment(1), { id: "in_1", kind: "invoice" }];
    show();
    const links = await screen.findAllByRole("link", { name: /^Receipt of/ });
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      "https://pay.stripe.example/receipts/1",
      "https://pay.stripe.example/receipts/2",
    ]);
    expect(links[0]).toHaveAttribute("rel", "noopener noreferrer");
  });

  it.each([
    ["is not among the listed ones", []],
    ["has no receipt", [payment(1, { receipt_url: null })]],
    ["cannot be looked up now", null],
  ])("names the payment when it %s", async (_case, invoices) => {
    api.entries = [entry("e1", "topup", { payment_id: "pi_1" })];
    api.invoices = invoices;
    show();
    await waitFor(() => expect(api.asked).toBe(1));
    expect(await screen.findByText("pi_1")).toBeInTheDocument();
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("gives a refund no receipt of the top-up, and asks for none without one", async () => {
    api.entries = [
      entry("e1", "spend", { request_id: "req_1" }),
      entry("e2", "topup_reversal", { payment_id: "pi_1" }),
      entry("e3", "grant"),
    ];
    api.invoices = [payment(1)];
    show();
    await waitFor(() => expect(reference(1)).toHaveTextContent("req_1"));
    expect(reference(2)).toHaveTextContent("pi_1");
    expect(reference(3)).toHaveTextContent("e3");
    expect(screen.queryByRole("link")).toBeNull();
    expect(api.asked).toBe(0);
  });
});
