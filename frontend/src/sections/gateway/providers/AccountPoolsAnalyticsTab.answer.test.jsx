import React from "react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";

// The server's own answer over two accounts, one with a refused sign-in. The
// server's test (futureagi/agentcc/tests/test_account_pool_analytics_answer.py)
// keeps this file equal to what it sends.
import answer from "../../../../../api_contracts/gateway/fixtures/account-pools-analytics.json";
import AccountPoolsAnalyticsTab from "./AccountPoolsAnalyticsTab";
import { faTestTheme } from "../__tests__/faTheme";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (url) =>
        Promise.resolve({
          data: url.includes("/analytics") ? answer : { accounts: [] },
        }),
    },
  };
});

const open = async () => {
  render(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient()}>
        <ThemeProvider theme={faTestTheme("light")}>
          <AccountPoolsAnalyticsTab />
        </ThemeProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  await screen.findByTestId("account-analytics-kpi-strip");
};
const row = (kind, id) =>
  within(screen.getByTestId(`account-analytics-row-${kind}-${id}`))
    .getAllByRole("cell")
    .map((cell) => cell.textContent);
const tab = (name) =>
  userEvent.click(screen.getByTestId(`account-analytics-subtab-${name}`));
const MINA = "00000000-0000-4000-8000-0000000000a1";

describe("Usage and logs with the server's answer", () => {
  it("says how many calls failed, for all and for each user, key and account", async () => {
    await open();
    expect(
      screen.getByTestId("account-analytics-kpi-requests"),
    ).toHaveTextContent("2 errors (50.0%)");
    expect(
      screen.getByTestId("account-analytics-kpi-tokens"),
    ).toHaveTextContent("1,000 cached · 25.0% cache hit");
    expect(
      screen.getByTestId("account-analytics-kpi-actors"),
    ).toHaveTextContent("2 active connected accounts");

    const mina = row("user", MINA);
    expect(mina.slice(0, 6)).toEqual([
      "Mina Parkmina@example.com",
      "3",
      "1,000 (40.0%)",
      "$0.02",
      "2 (66.7%)",
      "2",
    ]);
    expect(mina[6]).not.toBe("—");

    await tab("api_key");
    const key = row("api_key", "gw_key_backend");
    expect(key[0]).toBe("Backend keysk-agentcc-ab12");
    expect(key[4]).toBe("0 (0.0%)");

    await tab("account");
    const claude = row("account", "acct-claude");
    expect(claude[0]).toBe("Team Claudeanthropic-oauth · Team shared");
    expect(claude[4]).toBe("2 (100.0%)");
    expect(claude[5]).toBe("claude-sonnet-5-6");
    expect(claude[6]).not.toBe("—");
    expect(row("account", "acct-codex")[4]).toBe("0 (0.0%)");
  });

  it("names the user and the key of a recent call", async () => {
    await open();
    await tab("recent");
    const recent = within(screen.getByTestId("account-analytics-table-recent"));
    expect(recent.getAllByText("Mina Park")).toHaveLength(3);
    expect(recent.getByText("Backend key")).toBeInTheDocument();
    expect(recent.getAllByText("401")).toHaveLength(2);
  });
});
