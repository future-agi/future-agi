import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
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
import { oldHash, revision } from "./revisionFixture";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: { gateway: {} },
}));

const REVISIONS = "/agentcc/mcp/revisions/";
const CONFIG = "/agentcc/gateways/gw-1/config/";
const UPDATE = "/agentcc/gateways/gw-1/update-config/";
const theme = createTheme({ palette: palette("light"), typography });
let client;
let config;
let rows;

beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  rows = [revision];
  config = {
    mcp: {
      pinning: { pins: { "orders/lookup": oldHash, "orders/other": oldHash } },
    },
  };
  vi.mocked(axios.get).mockImplementation(async (url, options) => {
    if (url === REVISIONS)
      return {
        data: {
          status: true,
          result: {
            revisions: options.params.status === "pending" ? rows : [],
            gateway_synced: true,
          },
        },
      };
    if (url === CONFIG) return { data: { status: true, result: config } };
    throw new Error(`Unexpected GET ${url}`);
  });
  vi.mocked(axios.post).mockImplementation(async (url) => {
    if (url.endsWith("/reject/") || url.endsWith("/approve/")) {
      const row = rows[0];
      rows = [];
      return {
        data: {
          status: true,
          result: {
            ...row,
            status: url.endsWith("/reject/") ? "rejected" : "approved",
            gateway_synced: true,
          },
        },
      };
    }
    if (url === UPDATE)
      return {
        data: { status: true, result: { version: 2, gateway_synced: true } },
      };
    throw new Error(`Unexpected POST ${url}`);
  });
});
afterEach(() => {
  cleanup();
  client.clear();
});

async function ready(name, action) {
  const scope = await screen.findByRole("article", { name });
  const button = within(scope).getByRole(
    "button",
    /** @type {import("@testing-library/react").ByRoleOptions} */ ({
      name: action,
      exact: true,
    }),
  );
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  return screen.findByRole("dialog");
}

function body(dialog) {
  const id = dialog.getAttribute("aria-describedby");
  return (
    (id && document.getElementById(id)) ||
    dialog.querySelector(".MuiDialogContentText-root")
  );
}

function sentences(text) {
  return text.trim().split(/(?<=[.?!])\s+(?=[A-Z])/);
}

// D4: "<Verb> <thing>?" with the red or primary action named by the same
// verb, one consequence sentence, and the tool's name, never a pin key.
describe("revision confirms (D4, r6b)", () => {
  it.each([
    ["approve", "Approve", "Approve"],
    ["reject", "Reject", "Reject revision"],
  ])(
    "%s asks with the button's verb and one sentence",
    async (_, open, label) => {
      render(page());
      const dialog = await ready("orders / lookup revision", open);
      const title = dialog.querySelector(".MuiDialogTitle-root").textContent;
      expect(title).toMatch(new RegExp(`^${label.split(" ")[0]} .*lookup\\?$`));
      expect(sentences(body(dialog).textContent)).toHaveLength(1);
      expect(
        within(dialog).getByRole("button", { name: label, exact: true }),
      ).toBeVisible();
    },
  );

  it("pin asks with the button's verb and one sentence", async () => {
    delete config.mcp.pinning.pins["orders/lookup"];
    rows = [{ ...revision, reason: "new" }];
    render(page());
    const dialog = await ready(
      "orders / lookup revision",
      "Pin accepted revision",
    );
    const title = dialog.querySelector(".MuiDialogTitle-root").textContent;
    expect(title).toMatch(/^Pin .*lookup\?$/);
    expect(sentences(body(dialog).textContent)).toHaveLength(1);
    expect(
      within(dialog).getByRole("button", { name: "Pin", exact: true }),
    ).toBeVisible();
  });

  it.each([
    ["the last pin of a server", {}],
    ["one of several pins", { "orders/other": oldHash }],
  ])(
    "unpin of %s says Remove pin in the title, by tool name",
    async (_, extra) => {
      config.mcp.pinning.pins = { "orders/lookup": oldHash, ...extra };
      render(page());
      const dialog = await ready("orders/lookup pin", "Unpin");
      const title = dialog.querySelector(".MuiDialogTitle-root").textContent;
      expect(title).toBe("Remove pin for lookup?");
      expect(sentences(body(dialog).textContent)).toHaveLength(1);
      expect(
        within(dialog).getByRole("button", { name: "Remove pin", exact: true }),
      ).toBeVisible();
    },
  );
});

function page() {
  return (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <RevisionReview gatewayId="gw-1" organizationId="org-a" canEdit />
      </ThemeProvider>
    </QueryClientProvider>
  );
}

// D2: with nothing pending, accepted or pinned the page is one empty tile
// with one primary action, and the header button it repeats is hidden.
describe("tool revisions empty state (D2, r6b)", () => {
  it("shows one tile with Check for changes instead of three text lines", async () => {
    rows = [];
    config = { mcp: { pinning: { pins: {} } } };
    render(page());
    expect(
      await screen.findByText("No tool revisions to review"),
    ).toBeVisible();
    expect(
      screen.getAllByRole("button", { name: "Check for changes" }),
    ).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
    expect(screen.queryByText("No pending tool revisions.")).toBeNull();
    expect(screen.queryByText("No stored tool pins.")).toBeNull();
    expect(screen.queryByText("No recorded accepted definitions.")).toBeNull();
  });
});
