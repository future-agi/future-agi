import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import RegistryTab from "./RegistryTab";

// The add and edit dialog of the MCP registry tab, driven through the tab as
// an Owner or Admin uses it: POST /agentcc/mcp-registry/ with the six fields
// the API takes, PATCH /agentcc/mcp-registry/<id>/ with only what changed.

const org = vi.hoisted(() => ({ level: 8 }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: org.level }),
}));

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

const NAME_ERROR = "Use a reverse-DNS name, e.g. io.github.acme/weather";
const VERSION_ERROR = "Use letters, numbers, dots, dashes, + or _, e.g. 1.0.0";
const URL_ERROR = "Enter an http or https URL, e.g. https://mcp.acme.com/mcp";
const URL_USERINFO_ERROR = "Leave the user name and password out of the URL";

const ENTRY = {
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

function page(rows) {
  return {
    data: {
      count: rows.length,
      next: null,
      previous: null,
      total_pages: 1,
      current_page: 1,
      results: rows,
    },
  };
}

// What the app's axios (src/utils/axios.js) rejects with: the response body
// plus the HTTP status as statusCode.
function refuse(statusCode, body) {
  return Promise.reject({ statusCode, ...body });
}

const listCalls = () =>
  api.get.mock.calls.filter(([url]) => url === LIST_URL).length;

function succeeded(message) {
  return waitFor(() =>
    expect(snackbars).toContainEqual({
      message,
      options: { variant: "success" },
    }),
  );
}

async function openAdd() {
  renderMcp(<RegistryTab gatewayId="gw-1" />);
  const add = await screen.findAllByRole("button", { name: "Add entry" });
  fireEvent.click(add[0]);
  return screen.findByRole("dialog", { name: "Add registry entry" });
}

async function openEdit() {
  renderMcp(<RegistryTab gatewayId="gw-1" />);
  const row = await waitFor(() =>
    screen.getByRole("row", { name: /io\.github\.acme\/weather/ }),
  );
  fireEvent.click(
    within(row).getByRole("button", {
      name: "Actions for io.github.acme/weather",
    }),
  );
  fireEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
  return screen.findByRole("dialog", { name: "Edit io.github.acme/weather" });
}

const type = (dialog, name, value) =>
  fireEvent.change(within(dialog).getByRole("textbox", { name }), {
    target: { value },
  });

async function choose(dialog, label, option) {
  fireEvent.mouseDown(
    within(dialog).getByRole("combobox", { name: new RegExp(`^${label}`) }),
  );
  fireEvent.click(await screen.findByRole("option", { name: option }));
}

const submit = (dialog, label) =>
  within(dialog).getByRole("button", { name: label });

beforeEach(() => {
  org.level = 8;
  snackbars.length = 0;
  api.rows = [ENTRY];
  api.get.mockReset();
  api.post.mockReset();
  api.patch.mockReset();
  api.delete.mockReset();
  api.get.mockImplementation(async (url) => {
    if (url === LIST_URL) return page(api.rows);
    throw new Error(`unexpected GET ${url}`);
  });
  api.post.mockImplementation(async (_url, body) => {
    const created = { ...ENTRY, id: 9, ...body };
    api.rows = [...api.rows, created];
    return { data: { status: true, result: created } };
  });
  api.patch.mockImplementation(async (_url, body) => ({
    data: { status: true, result: { ...ENTRY, ...body } },
  }));
});

describe("adding a registry entry", () => {
  it("sends exactly the six fields the API takes", async () => {
    api.rows = [];
    const dialog = await openAdd();
    type(dialog, /^Name/, " io.github.acme/tickets ");
    type(dialog, /^Version/, "0.3.0");
    type(dialog, "Description", "Opens and tracks support tickets");
    type(dialog, "Remote URL", "https://mcp.acme.com/tickets");
    await choose(dialog, "Transport", "SSE");
    await choose(dialog, "Status", "Pending review");

    const before = listCalls();
    fireEvent.click(submit(dialog, "Add entry"));
    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    expect(api.post).toHaveBeenCalledWith("/agentcc/mcp-registry/", {
      name: "io.github.acme/tickets",
      version: "0.3.0",
      description: "Opens and tracks support tickets",
      remote_url: "https://mcp.acme.com/tickets",
      transport: "sse",
      review_status: "pending",
    });
    await succeeded("Added io.github.acme/tickets");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(listCalls()).toBeGreaterThan(before));
  });

  it("defaults to Streamable HTTP and Approved", async () => {
    const dialog = await openAdd();
    expect(
      within(dialog).getByText("Reverse-DNS, e.g. io.github.acme/weather"),
    ).toBeInTheDocument();
    type(dialog, /^Name/, "io.github.acme/maps");
    type(dialog, /^Version/, "1.0.0");
    fireEvent.click(submit(dialog, "Add entry"));
    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/agentcc/mcp-registry/", {
        name: "io.github.acme/maps",
        version: "1.0.0",
        description: "",
        remote_url: "",
        transport: "streamable-http",
        review_status: "approved",
      }),
    );
    await succeeded("Added io.github.acme/maps");
  });

  it("needs a name and a version before it can be added", async () => {
    const dialog = await openAdd();
    expect(submit(dialog, "Add entry")).toBeDisabled();
    type(dialog, /^Name/, "io.github.acme/maps");
    expect(submit(dialog, "Add entry")).toBeDisabled();
    fireEvent.click(submit(dialog, "Add entry"));
    expect(api.post).not.toHaveBeenCalled();
  });

  it.each([
    ["a name without a slash", /^Name/, "weather", NAME_ERROR],
    ["a name with a space", /^Name/, "io.github.acme/my weather", NAME_ERROR],
    ["a version with a space", /^Version/, "1.0 beta", VERSION_ERROR],
    [
      "a URL that is not http or https",
      "Remote URL",
      "ftp://mcp.acme.com",
      URL_ERROR,
    ],
    ["a URL with no host", "Remote URL", "https://", URL_ERROR],
    ["text that is not a URL", "Remote URL", "mcp.acme.com/mcp", URL_ERROR],
    ["a URL with a space", "Remote URL", "https://mcp.acme.com/a b", URL_ERROR],
    [
      "a URL with a backslash",
      "Remote URL",
      "https://mcp.acme.com\\tools",
      URL_ERROR,
    ],
    ["a URL with a tab", "Remote URL", "https://mcp.acme.com/\ttab", URL_ERROR],
    [
      "a URL with a user name and password",
      "Remote URL",
      "https://bot:hunter2@mcp.acme.com/mcp",
      URL_USERINFO_ERROR,
    ],
  ])("blocks %s", async (_, field, value, message) => {
    const dialog = await openAdd();
    type(dialog, /^Name/, "io.github.acme/maps");
    type(dialog, /^Version/, "1.0.0");
    type(dialog, field, value);
    expect(within(dialog).getByText(message)).toBeInTheDocument();
    expect(submit(dialog, "Add entry")).toBeDisabled();
    fireEvent.click(submit(dialog, "Add entry"));
    expect(api.post).not.toHaveBeenCalled();
    // The rejected value is never echoed back in the message.
    expect(within(dialog).queryByText(/hunter2/)).toBeNull();
  });

  it("says when the name and version are already in the registry", async () => {
    api.post.mockImplementationOnce(() =>
      refuse(409, {
        status: false,
        type: "conflict",
        code: "mcp_registry_entry_exists",
        message: "io.github.acme/weather@1.2.0 is already in the registry.",
      }),
    );
    const dialog = await openAdd();
    type(dialog, /^Name/, "io.github.acme/weather");
    type(dialog, /^Version/, "1.2.0");
    fireEvent.click(submit(dialog, "Add entry"));
    expect(
      await within(dialog).findByText(
        "io.github.acme/weather@1.2.0 is already in the registry.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("dialog", { name: "Add registry entry" }),
    ).toBeVisible();
    expect(snackbars.filter((s) => s.options?.variant === "success")).toEqual(
      [],
    );
  });

  it("shows the server's field error on its field", async () => {
    api.post.mockImplementationOnce(() =>
      refuse(400, {
        status: false,
        type: "validation_error",
        code: "invalid",
        message: "remote_url: Enter a valid URL.",
        attr: "remote_url",
        details: { remote_url: ["Enter a valid URL."] },
      }),
    );
    const dialog = await openAdd();
    type(dialog, /^Name/, "io.github.acme/maps");
    type(dialog, /^Version/, "1.0.0");
    type(dialog, "Remote URL", "https://mcp.acme.com/maps");
    fireEvent.click(submit(dialog, "Add entry"));
    await waitFor(() =>
      expect(
        within(dialog).getByRole("textbox", { name: "Remote URL" }),
      ).toHaveAccessibleDescription("Enter a valid URL."),
    );
    expect(
      within(dialog).getByRole("textbox", { name: "Remote URL" }),
    ).toHaveAttribute("aria-invalid", "true");
    // On its field, not in an alert that names the field's key.
    expect(within(dialog).queryByRole("alert")).toBeNull();
    expect(within(dialog).queryByText(/remote_url/)).toBeNull();
  });
});

describe("editing a registry entry", () => {
  it("opens with the entry's values", async () => {
    const dialog = await openEdit();
    expect(within(dialog).getByRole("textbox", { name: /^Name/ })).toHaveValue(
      "io.github.acme/weather",
    );
    expect(
      within(dialog).getByRole("textbox", { name: /^Version/ }),
    ).toHaveValue("1.2.0");
    expect(
      within(dialog).getByRole("textbox", { name: "Description" }),
    ).toHaveValue("Forecasts for any city");
    expect(
      within(dialog).getByRole("textbox", { name: "Remote URL" }),
    ).toHaveValue("https://mcp.acme.com/weather");
    expect(
      within(dialog).getByRole("combobox", { name: /^Transport/ }),
    ).toHaveTextContent("Streamable HTTP");
    expect(
      within(dialog).getByRole("combobox", { name: /^Status/ }),
    ).toHaveTextContent("Approved");
  });

  it("sends only the fields that changed", async () => {
    const dialog = await openEdit();
    expect(submit(dialog, "Save changes")).toBeDisabled();
    type(dialog, "Description", "Hourly forecasts for any city");
    const before = listCalls();
    fireEvent.click(submit(dialog, "Save changes"));
    await waitFor(() => expect(api.patch).toHaveBeenCalledTimes(1));
    expect(api.patch).toHaveBeenCalledWith("/agentcc/mcp-registry/7/", {
      description: "Hourly forecasts for any city",
    });
    await succeeded("Saved io.github.acme/weather");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(listCalls()).toBeGreaterThan(before));
  });

  it("sends a changed transport and status", async () => {
    const dialog = await openEdit();
    await choose(dialog, "Transport", "SSE");
    await choose(dialog, "Status", "Rejected");
    fireEvent.click(submit(dialog, "Save changes"));
    await waitFor(() =>
      expect(api.patch).toHaveBeenCalledWith("/agentcc/mcp-registry/7/", {
        transport: "sse",
        review_status: "rejected",
      }),
    );
    await succeeded("Saved io.github.acme/weather");
  });

  it("clears the remote URL when it is emptied", async () => {
    const dialog = await openEdit();
    type(dialog, "Remote URL", "");
    fireEvent.click(submit(dialog, "Save changes"));
    await waitFor(() =>
      expect(api.patch).toHaveBeenCalledWith("/agentcc/mcp-registry/7/", {
        remote_url: "",
      }),
    );
  });

  it("blocks an invalid version on edit", async () => {
    const dialog = await openEdit();
    type(dialog, /^Version/, "1.3 rc");
    expect(within(dialog).getByText(VERSION_ERROR)).toBeInTheDocument();
    expect(submit(dialog, "Save changes")).toBeDisabled();
    fireEvent.click(submit(dialog, "Save changes"));
    expect(api.patch).not.toHaveBeenCalled();
  });

  it("says when the new name and version are taken", async () => {
    api.patch.mockImplementationOnce(() =>
      refuse(409, {
        status: false,
        code: "mcp_registry_entry_exists",
        message: "io.github.acme/weather@2.0.0 is already in the registry.",
      }),
    );
    const dialog = await openEdit();
    type(dialog, /^Version/, "2.0.0");
    fireEvent.click(submit(dialog, "Save changes"));
    expect(
      await within(dialog).findByText(
        "io.github.acme/weather@2.0.0 is already in the registry.",
      ),
    ).toBeInTheDocument();
    expect(api.patch).toHaveBeenCalledWith("/agentcc/mcp-registry/7/", {
      version: "2.0.0",
    });
  });
});

// A greyed-out Add entry or Save changes says why in words under the form,
// and the button is described by that line, so the reason is there at a
// glance and on a touch screen, not only after a guess.
describe("why the dialog's button is disabled", () => {
  const reason = (dialog) =>
    within(dialog).queryByTestId("registry-entry-submit-reason");

  it("names the required fields still empty", async () => {
    const dialog = await openAdd();
    const button = submit(dialog, "Add entry");
    expect(button).toBeDisabled();
    expect(reason(dialog)).toHaveTextContent(
      "Fill in Name and Version to add the entry.",
    );
    expect(reason(dialog)).toBeVisible();
    expect(button).toHaveAccessibleDescription(
      "Fill in Name and Version to add the entry.",
    );
    type(dialog, /^Name/, "io.github.acme/maps");
    expect(reason(dialog)).toHaveTextContent(
      "Fill in Version to add the entry.",
    );
  });

  it("names the field to fix", async () => {
    const dialog = await openAdd();
    type(dialog, /^Name/, "io.github.acme/maps");
    type(dialog, /^Version/, "1.0.0");
    type(dialog, "Remote URL", "mcp.acme.com/mcp");
    expect(submit(dialog, "Add entry")).toBeDisabled();
    expect(reason(dialog)).toHaveTextContent(
      "Fix Remote URL to add the entry.",
    );
  });

  it("says nothing once the entry can be added", async () => {
    const dialog = await openAdd();
    type(dialog, /^Name/, "io.github.acme/maps");
    type(dialog, /^Version/, "1.0.0");
    const button = submit(dialog, "Add entry");
    expect(button).toBeEnabled();
    expect(reason(dialog)).toBeNull();
    expect(button).not.toHaveAttribute("aria-describedby");
  });

  it("asks for a change before an edit can be saved", async () => {
    const dialog = await openEdit();
    expect(submit(dialog, "Save changes")).toBeDisabled();
    expect(reason(dialog)).toHaveTextContent("Change a field to save.");
    type(dialog, "Description", "Hourly forecasts");
    expect(reason(dialog)).toBeNull();
  });
});
