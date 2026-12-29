import React from "react";
import { expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";
import DataRetentionSection from "../DataRetentionSection";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: vi.fn() },
  endpoints: {},
}));

it.each([
  ["no rows", { plan: "team", included_days: 30, data_types: [] }],
  ["no list of rows", { plan: "team", included_days: 30 }],
])("says so and reads again when the answer has %s", async (_, result) => {
  mocks.get.mockResolvedValueOnce({ data: { result } });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <DataRetentionSection plan="team" />
    </QueryClientProvider>,
  );

  expect(
    await screen.findByText(
      "Unable to load your current data retention settings",
    ),
  ).toBeInTheDocument();
  expect(screen.queryByTestId("retention-row-traces")).toBeNull();

  mocks.get.mockResolvedValueOnce({
    data: {
      result: {
        plan: "team",
        data_types: [{ data_type: "traces", label: "Traces", days: 90 }],
      },
    },
  });
  fireEvent.click(screen.getByRole("button", { name: /retry/i }));

  expect(await screen.findByTestId("retention-row-traces")).toHaveTextContent(
    "90 days",
  );
});
