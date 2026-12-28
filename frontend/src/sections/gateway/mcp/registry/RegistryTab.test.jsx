import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import RegistryTab from "./RegistryTab";

// The org's MCP server registry (agentcc/urls_mcp_registry.py): an Owner or
// Admin adds, edits and removes the org's own entries; every member reads the
// approved ones and the approved entries mirrored from the official registry.

const org = vi.hoisted(() => ({ level: 8 }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));

// A write test ends only once its success snackbar has landed.
const snackbars = vi.hoisted(() => []);
vi.mock("notistack", () => ({
  enqueueSnackbar: (message, options) => snackbars.push({ message, options }),
}));

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
  rows: [],
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: api.get,
      post: api.post,
      patch: api.patch,
      delete: api.delete,
    },
  };
});

const LIST_URL = "/agentcc/mcp-registry/";

const ORG_ENTRY = {
  id: 7,
  name: "io.github.acme/weather",
  version: "1.2.0",
  description: "Forecasts for any city",
  remote_url: "https://mcp.acme.com/weather",
  transport: "streamable-http",
  source: "org",
  review_status: "approved",
  mirror: false,
  editable: true,
  server_json: {
    name: "io.github.acme/weather",
    version: "1.2.0",
    description: "Forecasts for any city",
    remotes: [{ type: "streamable-http", url: "https://mcp.acme.com/weather" }],
  },
  probe: null,
  reviewed_at: "2026-11-20T10:00:00Z",
  created_at: "2026-11-20T10:00:00Z",
  updated_at: "2026-11-20T10:00:00Z",
};

const PENDING_ENTRY = {
  ...ORG_ENTRY,
  id: 8,
  name: "io.github.acme/tickets",
  version: "0.3.0",
  description: "",
  remote_url: "",
  transport: "sse",
  review_status: "pending",
  server_json: { name: "io.github.acme/tickets", version: "0.3.0" },
  reviewed_at: null,
};

const MIRROR_ENTRY = {
  ...ORG_ENTRY,
  id: 3,
  name: "io.modelcontextprotocol/everything",
  version: "2025.1.0",
  description: "Every MCP feature in one server",
  remote_url: "https://everything.example.com/mcp",
  source: "mirror",
  mirror: true,
  editable: false,
  server_json: {
    name: "io.modelcontextprotocol/everything",
    version: "2025.1.0",
    description: "Every MCP feature in one server",
    remotes: [
      { type: "streamable-http", url: "https://everything.example.com/mcp" },
    ],
  },
};

// One page of the list, as the API's paginator cuts it (?page=&limit=,
// 50 a page by default).
function page(rows, params = {}) {
  const limit = params.limit || 50;
  const current = params.page || 1;
  const totalPages = Math.max(1, Math.ceil(rows.length / limit));
  // DRF's paginator refuses a page past the last.
  if (current > totalPages) return refuse(404, { detail: "Invalid page." });
  return {
    data: {
      count: rows.length,
      next: current < totalPages ? `${LIST_URL}?page=${current + 1}` : null,
      previous: current > 1 ? `${LIST_URL}?page=${current - 1}` : null,
      total_pages: totalPages,
      current_page: current,
      results: rows.slice((current - 1) * limit, current * limit),
    },
  };
}

// What the app's axios (src/utils/axios.js) rejects with: the response body
// plus the HTTP status as statusCode.
function refuse(statusCode, body) {
  return Promise.reject({ statusCode, ...body });
}

function listParams() {
  return api.get.mock.calls
    .filter(([url]) => url === LIST_URL)
    .map(([, config]) => config?.params);
}

function atPhoneWidth() {
  window.matchMedia = vi.fn((query) => ({
    matches: /max-width:\s*639/.test(query),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
}

function listCalls() {
  return api.get.mock.calls.filter(([url]) => url === LIST_URL).length;
}

function rowOf(name) {
  return screen.getByRole("row", {
    name: new RegExp(name.replace(/\./g, "\\.")),
  });
}

async function openRowMenu(name) {
  const row = await waitFor(() => rowOf(name));
  fireEvent.click(
    within(row).getByRole("button", { name: `Actions for ${name}` }),
  );
  return screen.findByRole("menu");
}

function succeeded(message) {
  return waitFor(() =>
    expect(snackbars).toContainEqual({
      message,
      options: { variant: "success" },
    }),
  );
}

const originalMatchMedia = window.matchMedia;

beforeEach(() => {
  org.level = 8;
  snackbars.length = 0;
  api.rows = [ORG_ENTRY, PENDING_ENTRY, MIRROR_ENTRY];
  api.get.mockReset();
  api.post.mockReset();
  api.patch.mockReset();
  api.delete.mockReset();
  api.get.mockImplementation(async (url, config) => {
    if (url === LIST_URL) return page(api.rows, config?.params);
    throw new Error(`unexpected GET ${url}`);
  });
  api.delete.mockImplementation(async (url) => {
    api.rows = api.rows.filter((row) => `${LIST_URL}${row.id}/` !== url);
    return { data: { status: true, result: { deleted: true, id: 7 } } };
  });
});

afterEach(() => {
  window.matchMedia = originalMatchMedia;
});

describe("RegistryTab words", () => {
  const BLOCKS_NOTHING =
    /This list blocks nothing: to block a server, use Gateway settings > Deny rules\./;
  const sourceFilter = () => screen.queryByRole("combobox", { name: /Source/ });

  it("says that the list blocks no server, also beside the status", async () => {
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    expect(await screen.findByText(BLOCKS_NOTHING)).toBeInTheDocument();
    expect(screen.queryByText(/may use/)).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: "Add entry" }));
    expect(
      await screen.findByText(
        "Teams see approved entries. A rejected server still works where it is added.",
      ),
    ).toBeInTheDocument();
  });

  it("does not tell a member of rules that they cannot change", async () => {
    org.level = 1;
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    await waitFor(() => rowOf("io.github.acme/weather"));
    expect(screen.queryByText(BLOCKS_NOTHING)).toBeNull();
    expect(
      screen.getByText("MCP servers your organization recommends."),
    ).toBeInTheDocument();
  });

  it("names the official registry only where the page has an entry of it", async () => {
    const { unmount } = renderMcp(<RegistryTab gatewayId="gw-1" />);
    await waitFor(() => rowOf("io.modelcontextprotocol/everything"));
    expect(sourceFilter()).not.toBeNull();
    expect(
      screen.getByText(/the official registry are read-only/),
    ).toBeVisible();
    unmount();

    api.rows = [ORG_ENTRY, PENDING_ENTRY];
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    await waitFor(() => rowOf("io.github.acme/weather"));
    expect(sourceFilter()).toBeNull();
    expect(screen.queryByText(/official registry/i)).toBeNull();
  });
});

describe("RegistryTab list", () => {
  it("lists the registry's entries with their source, status and URL", async () => {
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    const row = await waitFor(() => rowOf("io.github.acme/weather"));
    expect(within(row).getByText("1.2.0")).toBeInTheDocument();
    expect(within(row).getByText("Forecasts for any city")).toBeInTheDocument();
    expect(within(row).getByText("Your organization")).toBeInTheDocument();
    expect(within(row).getByText("Approved")).toBeInTheDocument();
    expect(
      within(row).getByText("https://mcp.acme.com/weather"),
    ).toBeInTheDocument();

    const pending = rowOf("io.github.acme/tickets");
    expect(within(pending).getByText("Pending review")).toBeInTheDocument();

    const mirror = rowOf("io.modelcontextprotocol/everything");
    expect(within(mirror).getByText("2025.1.0")).toBeInTheDocument();
    expect(within(mirror).getByText("Official registry")).toBeInTheDocument();
    expect(
      within(mirror).getByText("https://everything.example.com/mcp"),
    ).toBeInTheDocument();
    expect(within(mirror).queryByText("Your organization")).toBeNull();
  });

  it("reads the list from GET /agentcc/mcp-registry/", async () => {
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    await waitFor(() => rowOf("io.github.acme/weather"));
    expect(api.get).toHaveBeenCalledWith(LIST_URL, {
      params: { page: 1, limit: 200 },
    });
  });

  it("shows the rows as stacked cards at 390 px", async () => {
    atPhoneWidth();
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    const list = await screen.findByRole("list", { name: "Registry entries" });
    expect(screen.queryByRole("table")).toBeNull();
    expect(
      within(list).getByText("io.github.acme/weather"),
    ).toBeInTheDocument();
    expect(
      within(list).getByText("Official registry", { exact: false }),
    ).toBeInTheDocument();
  });
});

describe("RegistryTab roles", () => {
  it.each([8, 15])(
    "lets an Owner or Admin (level %s) add, edit and remove the org's entries",
    async (level) => {
      org.level = level;
      renderMcp(<RegistryTab gatewayId="gw-1" />);
      await waitFor(() => rowOf("io.github.acme/weather"));
      expect(screen.getByRole("button", { name: "Add entry" })).toBeEnabled();

      const menu = await openRowMenu("io.github.acme/weather");
      expect(
        within(menu).getByRole("menuitem", { name: "Edit" }),
      ).toBeInTheDocument();
      expect(
        within(menu).getByRole("menuitem", { name: "Remove" }),
      ).toBeInTheDocument();
    },
  );

  it("disables edit and remove on an entry mirrored from the official registry, and says why", async () => {
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    const mirror = await waitFor(() =>
      rowOf("io.modelcontextprotocol/everything"),
    );
    expect(within(mirror).queryByText("Edit")).toBeNull();
    expect(within(mirror).queryByText("Remove")).toBeNull();

    const menu = await openRowMenu("io.modelcontextprotocol/everything");
    const edit = within(menu).getByRole("menuitem", { name: "Edit" });
    const remove = within(menu).getByRole("menuitem", { name: "Remove" });
    expect(edit).toHaveAttribute("aria-disabled", "true");
    expect(remove).toHaveAttribute("aria-disabled", "true");
    expect(
      within(menu).getByText(
        "Entries from the official registry are read-only.",
      ),
    ).toBeInTheDocument();

    fireEvent.click(edit);
    fireEvent.click(remove);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(api.delete).not.toHaveBeenCalled();
  });

  it.each([3, 1, null])(
    "shows a member (level %s) the entries read-only",
    async (level) => {
      org.level = level;
      api.rows = [
        { ...ORG_ENTRY, editable: false },
        { ...MIRROR_ENTRY, editable: false },
      ];
      renderMcp(<RegistryTab gatewayId="gw-1" />);
      await waitFor(() => rowOf("io.github.acme/weather"));
      // The page frame's notice says why once, above every tab; the tab
      // repeats no loose reason line of its own.
      expect(screen.queryByText("Owner or Admin only")).toBeNull();
      expect(screen.queryByText(/Owner or Admin/)).toBeNull();
      expect(screen.queryByText("Edit")).toBeNull();
      expect(screen.queryByText("Remove")).toBeNull();

      // Add entry stays in view, disabled, with the reason on hover.
      const add = screen.getByRole("button", { name: "Add entry" });
      expect(add).toBeDisabled();
      fireEvent.mouseOver(add.parentElement);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        "Owner or Admin only",
      );

      // The row menu holds Edit and Remove, disabled, with the reason.
      const menu = await openRowMenu("io.github.acme/weather");
      const edit = within(menu).getByRole("menuitem", { name: "Edit" });
      const remove = within(menu).getByRole("menuitem", { name: "Remove" });
      expect(edit).toHaveAttribute("aria-disabled", "true");
      expect(remove).toHaveAttribute("aria-disabled", "true");
      expect(
        within(menu).getByText(
          "Only an Owner or Admin can edit or remove entries.",
        ),
      ).toBeInTheDocument();
      fireEvent.click(edit);
      fireEvent.click(remove);
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(api.delete).not.toHaveBeenCalled();
    },
  );
});

describe("RegistryTab states", () => {
  it("shows a loading skeleton while the list loads", async () => {
    api.get.mockImplementation(() => new Promise(() => {}));
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    expect(
      await screen.findByRole("progressbar", { name: "Loading" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: /io\.github/ })).toBeNull();
  });

  it("shows stacked card skeletons while loading at 390 px", async () => {
    atPhoneWidth();
    api.get.mockImplementation(() => new Promise(() => {}));
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    expect(await screen.findByTestId("stacked-cards-skeleton")).toBeTruthy();
  });

  it("offers an Owner or Admin Add entry on the empty registry", async () => {
    api.rows = [];
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    expect(
      await screen.findByText("No registry entries yet"),
    ).toBeInTheDocument();
    const add = screen.getAllByRole("button", { name: "Add entry" });
    expect(add).toHaveLength(1);
    fireEvent.click(add[0]);
    expect(
      await screen.findByRole("dialog", { name: "Add registry entry" }),
    ).toBeInTheDocument();
  });

  it("offers a member no action on the empty registry", async () => {
    org.level = 3;
    api.rows = [];
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    expect(
      await screen.findByText("No registry entries yet"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add entry" })).toBeNull();
    // Who can add entries is the page frame's notice, said once.
    expect(screen.queryByText(/Owner or Admin/)).toBeNull();
  });

  it("shows the API's message and retries the read", async () => {
    let fail = true;
    api.get.mockImplementation(async (url) => {
      if (url !== LIST_URL) throw new Error(`unexpected GET ${url}`);
      if (fail)
        return refuse(503, {
          status: false,
          code: "service_unavailable",
          message: "The registry is busy. Try again shortly.",
        });
      return page(api.rows);
    });
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    expect(
      await screen.findByText("The registry is busy. Try again shortly."),
    ).toBeInTheDocument();
    expect(screen.getByText("The registry could not be loaded")).toBeVisible();
    const before = listCalls();
    fail = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => rowOf("io.github.acme/weather"));
    expect(listCalls()).toBeGreaterThan(before);
  });
});

describe("RegistryTab remove", () => {
  it("asks first, then removes the entry and reads the list again", async () => {
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    const menu = await openRowMenu("io.github.acme/weather");
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Remove" }));

    const confirm = await screen.findByRole("dialog", {
      name: "Remove registry entry?",
    });
    expect(
      within(confirm).getByText(/io\.github\.acme\/weather 1\.2\.0/),
    ).toBeInTheDocument();
    expect(api.delete).not.toHaveBeenCalled();

    const before = listCalls();
    fireEvent.click(
      within(confirm).getByRole("button", { name: "Remove entry" }),
    );
    await waitFor(() =>
      expect(api.delete).toHaveBeenCalledWith("/agentcc/mcp-registry/7/"),
    );
    await succeeded("Removed io.github.acme/weather");
    await waitFor(() => expect(listCalls()).toBeGreaterThan(before));
    await waitFor(() =>
      expect(screen.queryByText("Forecasts for any city")).toBeNull(),
    );
  });

  it("keeps the entry when the confirmation is cancelled", async () => {
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    const menu = await openRowMenu("io.github.acme/weather");
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Remove" }));
    const confirm = await screen.findByRole("dialog", {
      name: "Remove registry entry?",
    });
    fireEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(api.delete).not.toHaveBeenCalled();
    expect(rowOf("io.github.acme/weather")).toBeInTheDocument();
  });

  it("says why a remove failed", async () => {
    api.delete.mockImplementationOnce(() =>
      refuse(403, {
        status: false,
        code: "mcp_registry_entry_read_only",
        message: "Entries from the official registry cannot be changed.",
      }),
    );
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    const menu = await openRowMenu("io.github.acme/weather");
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Remove" }));
    const confirm = await screen.findByRole("dialog", {
      name: "Remove registry entry?",
    });
    fireEvent.click(
      within(confirm).getByRole("button", { name: "Remove entry" }),
    );
    await waitFor(() =>
      expect(snackbars).toContainEqual({
        message: "Entries from the official registry cannot be changed.",
        options: { variant: "error" },
      }),
    );
  });
});

describe("RegistryTab search and filters", () => {
  it("narrows the list by name, description or URL", async () => {
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    await waitFor(() => rowOf("io.github.acme/weather"));
    const search = screen.getByRole("textbox", { name: "Search entries" });

    fireEvent.change(search, { target: { value: "forecasts" } });
    expect(rowOf("io.github.acme/weather")).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: /tickets/ })).toBeNull();
    expect(screen.queryByRole("row", { name: /everything/ })).toBeNull();

    fireEvent.change(search, { target: { value: "EVERYTHING.example.com" } });
    expect(rowOf("io.modelcontextprotocol/everything")).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: /weather/ })).toBeNull();

    fireEvent.change(search, { target: { value: "acme/tickets" } });
    expect(rowOf("io.github.acme/tickets")).toBeInTheDocument();
    expect(screen.getByText("1 of 3 entries")).toBeInTheDocument();
  });

  it("narrows the list to one review status", async () => {
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    await waitFor(() => rowOf("io.github.acme/weather"));
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Status" }));
    fireEvent.click(
      await screen.findByRole("option", { name: "Pending review" }),
    );
    expect(rowOf("io.github.acme/tickets")).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: /weather/ })).toBeNull();
    expect(screen.queryByRole("row", { name: /everything/ })).toBeNull();
  });

  it("narrows the list to one source", async () => {
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    await waitFor(() => rowOf("io.github.acme/weather"));
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Source" }));
    fireEvent.click(
      await screen.findByRole("option", { name: "Official registry" }),
    );
    expect(rowOf("io.modelcontextprotocol/everything")).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: /weather/ })).toBeNull();
    expect(screen.queryByRole("row", { name: /tickets/ })).toBeNull();
  });

  it("says when nothing matches and clears the filters", async () => {
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    await waitFor(() => rowOf("io.github.acme/weather"));
    fireEvent.change(screen.getByRole("textbox", { name: "Search entries" }), {
      target: { value: "no such server" },
    });
    expect(screen.getByText("No entries match")).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: /io\./ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(rowOf("io.github.acme/weather")).toBeInTheDocument();
    expect(rowOf("io.github.acme/tickets")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Search entries" })).toHaveValue(
      "",
    );
  });

  it("keeps Add entry in the filter bar for an Owner or Admin", async () => {
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    await waitFor(() => rowOf("io.github.acme/weather"));
    const bar = screen.getByRole("search");
    fireEvent.click(within(bar).getByRole("button", { name: "Add entry" }));
    expect(
      await screen.findByRole("dialog", { name: "Add registry entry" }),
    ).toBeInTheDocument();
  });
});

describe("RegistryTab pages", () => {
  // 201 of the org's own entries: one more than a page of 200 holds.
  const many = Array.from({ length: 201 }, (_, i) => {
    const n = String(i + 1).padStart(3, "0");
    return {
      ...ORG_ENTRY,
      id: 1000 + i,
      name: `io.github.acme/tool-${n}`,
      description: `Tool ${n}`,
      server_json: { name: `io.github.acme/tool-${n}`, version: "1.2.0" },
    };
  });

  // A page of 200 rows is slow to query by role: find the name's text and
  // the row menu by its label instead.
  const findCell = (name) => screen.findByText(name, {}, { timeout: 5000 });
  async function openMenuOf(name) {
    fireEvent.click(screen.getByLabelText(`Actions for ${name}`));
    return screen.findByRole("menu");
  }

  it("reaches and manages an entry past the first 200", async () => {
    api.rows = many;
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    expect(await findCell("io.github.acme/tool-001")).toBeInTheDocument();
    expect(screen.getByText("io.github.acme/tool-200")).toBeInTheDocument();
    expect(screen.queryByText("io.github.acme/tool-201")).toBeNull();
    expect(screen.getByText("1–200 of 201")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(await findCell("io.github.acme/tool-201")).toBeInTheDocument();
    expect(listParams()).toContainEqual({ page: 2, limit: 200 });
    expect(screen.queryByText("io.github.acme/tool-001")).toBeNull();
    expect(screen.getByText("201–201 of 201")).toBeInTheDocument();

    const menu = await openMenuOf("io.github.acme/tool-201");
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Edit" }));
    expect(
      await screen.findByRole("dialog", {
        name: "Edit io.github.acme/tool-201",
      }),
    ).toBeInTheDocument();
  });

  it("goes back a page when the last entry on the last page is removed", async () => {
    api.rows = many;
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    await findCell("io.github.acme/tool-001");
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    await findCell("io.github.acme/tool-201");
    const menu = await openMenuOf("io.github.acme/tool-201");
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Remove" }));
    const confirm = await screen.findByRole("dialog", {
      name: "Remove registry entry?",
    });
    fireEvent.click(
      within(confirm).getByRole("button", { name: "Remove entry" }),
    );
    await succeeded("Removed io.github.acme/tool-201");
    expect(await findCell("io.github.acme/tool-200")).toBeInTheDocument();
    expect(listParams().at(-1)).toEqual({ page: 1, limit: 200 });
    expect(screen.queryByText("The registry could not be loaded")).toBeNull();
    expect(screen.getByText("1–200 of 200")).toBeInTheDocument();
  });

  it("pages the stacked cards at 390 px too", async () => {
    atPhoneWidth();
    api.rows = many;
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    const list = await screen.findByRole("list", { name: "Registry entries" });
    expect(within(list).getByText("io.github.acme/tool-001")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    await waitFor(() =>
      expect(
        within(
          screen.getByRole("list", { name: "Registry entries" }),
        ).getByText("io.github.acme/tool-201"),
      ).toBeInTheDocument(),
    );
  });

  it("shows no page controls when every entry fits on one page", async () => {
    renderMcp(<RegistryTab gatewayId="gw-1" />);
    await waitFor(() => rowOf("io.github.acme/weather"));
    expect(screen.queryByRole("button", { name: "Next page" })).toBeNull();
  });
});
