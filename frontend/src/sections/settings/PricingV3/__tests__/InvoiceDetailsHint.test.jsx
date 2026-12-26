import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "src/utils/test-utils";
import InvoiceDetailsHint from "../InvoiceDetailsHint";

const mockGet = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", () => ({
  default: { get: mockGet },
  endpoints: { stripe: { getBillingDetails: "/usage/get-billing-details/" } },
}));

const show = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <InvoiceDetailsHint />
    </QueryClientProvider>,
  );

describe("InvoiceDetailsHint", () => {
  beforeEach(() => {
    mockGet.mockReset();
  });

  it("says before the payment what the invoice will lack", async () => {
    mockGet.mockResolvedValue({
      data: {
        billing_info: { name: "Jo", email: "jo@example.com", tax_id: "" },
      },
    });
    show();

    expect(await screen.findByTestId("invoice-details-hint")).toHaveTextContent(
      "Your invoice will have no company name, address or tax ID. Add them before you pay",
    );
    expect(screen.getByRole("link")).toHaveAttribute(
      "href",
      "/dashboard/settings/billing#billing-details",
    );
  });

  it.each([
    ["the company is known", { company: "Example GmbH" }],
    ["the tax ID is known", { tax_id: "DE123456789" }],
    ["the details cannot be read", null],
  ])("says nothing when %s", async (_name, details) => {
    if (details) mockGet.mockResolvedValue({ data: { billing_info: details } });
    else mockGet.mockRejectedValue({ statusCode: 500 });
    show();

    await waitFor(() => expect(mockGet).toHaveBeenCalled());
    await new Promise((done) => setTimeout(done, 20));
    expect(
      screen.queryByTestId("invoice-details-hint"),
    ).not.toBeInTheDocument();
  });
});
