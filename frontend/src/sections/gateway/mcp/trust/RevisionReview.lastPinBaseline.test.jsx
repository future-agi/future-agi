import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import axios from "src/utils/axios";
import RevisionReview from "./RevisionReview";
import { oldHash } from "./revisionFixture";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: { gateway: {} },
}));

const theme = createTheme({ palette: palette("light"), typography });
const warning =
  "This is the last pin for this server, so removing it also disables automatic baselines for this organization.";
const removed = { "orders/lookup": null };
let client;

function page(pinning) {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  vi.mocked(axios.get).mockImplementation(async (url) => {
    if (url === "/agentcc/mcp/revisions/")
      return {
        data: { status: true, result: { revisions: [], gateway_synced: true } },
      };
    if (url === "/agentcc/gateways/gw-1/config/")
      return { data: { status: true, result: { mcp: { pinning } } } };
    throw new Error(`Unexpected GET ${url}`);
  });
  vi.mocked(axios.post).mockResolvedValue({
    data: { status: true, result: { version: 2, gateway_synced: true } },
  });
  return (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <RevisionReview gatewayId="gw-1" organizationId="org-a" canEdit />
      </ThemeProvider>
    </QueryClientProvider>
  );
}

afterEach(() => {
  cleanup();
  client.clear();
  vi.clearAllMocks();
});

it.each([
  {
    name: "removing a server's last pin disables automatic baselines by default",
    policy: {},
    otherPins: { "orders-archive/lookup": oldHash },
    warns: true,
    patch: { pins: removed, auto_baseline: false },
  },
  {
    name: "removing one of several pins leaves automatic baselines enabled",
    policy: { auto_baseline: true },
    otherPins: { "orders/other": oldHash },
    warns: false,
    patch: { pins: removed },
  },
  {
    name: "removing the last pin leaves an already disabled baseline untouched",
    policy: { auto_baseline: false },
    otherPins: {},
    warns: false,
    patch: { pins: removed },
  },
])("$name", async ({ policy, otherPins, warns, patch }) => {
  render(page({ ...policy, pins: { "orders/lookup": oldHash, ...otherPins } }));
  const row = await screen.findByRole("article", { name: "orders/lookup pin" });
  const unpin = within(row).getByRole("button", { name: "Unpin" });
  await waitFor(() => expect(unpin).toBeEnabled());
  fireEvent.click(unpin);

  const dialog = await screen.findByRole("dialog");
  if (warns) expect(within(dialog).getByText(warning)).toBeVisible();
  else expect(within(dialog).queryByText(warning)).not.toBeInTheDocument();
  expect(axios.post).not.toHaveBeenCalled();
  fireEvent.click(within(dialog).getByRole("button", { name: "Remove pin" }));
  await waitFor(() =>
    expect(vi.mocked(axios.post).mock.calls).toStrictEqual([
      [
        "/agentcc/gateways/gw-1/update-config/",
        { mcp: { pinning: patch } },
        { timeout: 30000, headers: { "X-Organization-Id": "org-a" } },
      ],
    ]),
  );
});
