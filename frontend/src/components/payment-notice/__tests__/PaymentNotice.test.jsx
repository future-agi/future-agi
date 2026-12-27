import React from "react";
import { MemoryRouter } from "react-router-dom";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

import PaymentNotice from "../PaymentNotice";

const mockGet = vi.fn();
let mockRole = "Owner";
let mockCloud = true;

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGet(...args) },
  endpoints: {
    settings: { v2: { notifications: "/usage/v2/notifications/" } },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { organization_role: mockRole } }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: mockCloud }),
}));

const PAST_DUE = {
  id: "payment-past-due",
  type: "warning",
  message: "Your last payment did not go through.",
  dismissible: true,
};
const UNPAID = {
  id: "payment-unpaid",
  type: "error",
  message: "Usage is blocked because an invoice is unpaid.",
  dismissible: false,
};
const BUDGET = { id: "warn-ai_credits", type: "warning", message: "Budget" };

const reply = (...banners) =>
  mockGet.mockResolvedValue({ data: { result: { banners } } });

function renderNotice(path = "/dashboard/observe") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <MemoryRouter initialEntries={[path]}>
      <QueryClientProvider client={client}>
        <PaymentNotice />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

const settled = () => waitFor(() => expect(mockGet).toHaveBeenCalled());

describe("PaymentNotice", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    mockRole = "Owner";
    mockCloud = true;
    reply(BUDGET, PAST_DUE);
  });

  it.each(["Owner", "Admin"])(
    "tells the %s about a failed payment and leads to billing",
    async (role) => {
      mockRole = role;
      renderNotice();
      const notice = await screen.findByTestId("payment-notice");
      expect(notice).toHaveTextContent("Your last payment did not go through.");
      expect(notice).not.toHaveTextContent("Budget");
      expect(
        screen.getByRole("link", { name: "Open billing" }),
      ).toHaveAttribute("href", "/dashboard/settings/billing");
    },
  );

  it("can be put away for the session while nothing is blocked", async () => {
    const { unmount } = renderNotice();
    fireEvent.click(await screen.findByRole("button", { name: "Dismiss" }));
    expect(screen.queryByTestId("payment-notice")).not.toBeInTheDocument();

    unmount();
    renderNotice();
    await settled();
    expect(screen.queryByTestId("payment-notice")).not.toBeInTheDocument();
  });

  it("comes back, and stays, once usage is blocked", async () => {
    sessionStorage.setItem("payment-notice-dismissed", "payment-past-due");
    reply(UNPAID);
    renderNotice();
    expect(await screen.findByTestId("payment-notice")).toHaveTextContent(
      "Usage is blocked",
    );
    expect(
      screen.queryByRole("button", { name: "Dismiss" }),
    ).not.toBeInTheDocument();
  });

  it("shows nothing for budget notices alone", async () => {
    reply(BUDGET);
    renderNotice();
    await settled();
    expect(screen.queryByTestId("payment-notice")).not.toBeInTheDocument();
  });

  it.each(["/dashboard/settings/billing", "/dashboard/settings/usage-summary"])(
    "is not repeated on %s, which lists the notices itself",
    async (path) => {
      renderNotice(path);
      await settled();
      expect(screen.queryByTestId("payment-notice")).not.toBeInTheDocument();
    },
  );

  it.each([
    ["members, who cannot pay", () => (mockRole = "Member")],
    ["servers without billing", () => (mockCloud = false)],
  ])("does not ask for %s", (_name, set) => {
    set();
    renderNotice();
    expect(mockGet).not.toHaveBeenCalled();
    expect(screen.queryByTestId("payment-notice")).not.toBeInTheDocument();
  });
});
