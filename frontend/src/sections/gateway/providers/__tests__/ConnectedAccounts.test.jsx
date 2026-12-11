import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import axios from "src/utils/axios";
import ConnectedAccountsPage from "../ConnectedAccountsPage";

const mockNavigate = vi.fn();
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => mockNavigate };
});

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
}));

describe("ConnectedAccountsPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axios.get.mockImplementation((url) => {
      const normalized = String(url || "").replace(/\/+$/, "");
      if (normalized === "/agentcc/account-pools") {
        return Promise.resolve({
          data: {
            accounts: [
              {
                id: "acc_codex_1",
                label: "Team Codex",
                provider: "openai-codex",
                scope: "workspace",
                paused: false,
              },
            ],
          },
        });
      }
      if (normalized === "/agentcc/account-pools/analytics") {
        return Promise.resolve({
          data: {
            summary: {
              total_requests: 12,
              total_tokens: 4500,
              total_cost_usd: 0.042,
              unique_users: 2,
              unique_api_keys: 1,
            },
            by_account: [
              {
                account_pool_id: "acc_codex_1",
                label: "Team Codex",
                provider: "openai-codex",
                requests: 12,
                tokens: 4500,
                cost_usd: 0.042,
              },
            ],
            by_user: [
              {
                user_id: "u1",
                email: "alice@example.com",
                requests: 12,
                tokens: 4500,
                cost_usd: 0.042,
              },
            ],
            by_api_key: [
              {
                api_key_id: "gw_key_1",
                name: "Prod Key",
                requests: 12,
                tokens: 4500,
                cost_usd: 0.042,
              },
            ],
          },
        });
      }
      return Promise.resolve({ data: {} });
    });
  });

  it("renders OAuth connected accounts and supports logs drilldown", async () => {
    render(
      <MemoryRouter>
        <ConnectedAccountsPage />
      </MemoryRouter>,
    );

    expect(await screen.findByText("Team Codex")).toBeTruthy();
    expect(screen.getByText("openai-codex")).toBeTruthy();
    expect(screen.getByText("Connect OAuth Account")).toBeTruthy();

    fireEvent.click(screen.getByText("Logs"));
    expect(mockNavigate).toHaveBeenCalledWith(
      "/dashboard/gateway/logs?account_pool_id=acc_codex_1",
    );
  });

  it("renders per-user and per-API-key analytics tab with logs drilldown", async () => {
    render(
      <MemoryRouter>
        <ConnectedAccountsPage />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("tab", { name: "Analytics" }));

    await waitFor(() => {
      expect(screen.getByText("alice@example.com")).toBeTruthy();
      expect(screen.getByText("Prod Key")).toBeTruthy();
    });

    fireEvent.click(screen.getByText("View logs"));
    expect(mockNavigate).toHaveBeenCalledWith(
      "/dashboard/gateway/logs?account_pool_id=acc_codex_1",
    );
  });
});
