import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import DenyListPanels from "./DenyListPanels";

const h = vi.hoisted(() => ({
  orgLevel: 8,
  config: null,
  isLoading: false,
  error: null,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: h.orgLevel }),
}));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn() },
  endpoints: {
    gateway: {
      orgConfig: { active: "/agentcc/org-configs/active/" },
      config: (id) => `/agentcc/gateways/${id}/config/`,
      updateConfig: (id) => `/agentcc/gateways/${id}/update-config/`,
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({
    data: h.config,
    isLoading: h.isLoading,
    error: h.error,
  }),
}));

import axios from "src/utils/axios";

const STORED = {
  tool_policy: {
    enabled: true,
    default_action: "reject",
    max_tools_per_request: 5,
    allow: ["search"],
    deny: ["shell", "fs_write"],
  },
  managed_models: {
    enabled: true,
    allow_models: ["gpt-*"],
    deny_models: ["gpt-4o"],
    deny_vendors: ["acme"],
  },
};

const panels = (props = {}) => (
  <QueryClientProvider
    client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
  >
    <DenyListPanels {...props} />
  </QueryClientProvider>
);
const renderPanels = (props) => render(panels(props));

const panel = (key) => screen.getByTestId(`deny-list-${key}`);

describe("Deny list panels", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.orgLevel = 8;
    h.config = STORED;
    h.isLoading = false;
    h.error = null;
    axios.post.mockResolvedValue({
      data: { result: { gateway_synced: true } },
    });
  });

  it("lists the tool, model and vendor entries as chips in three panels", () => {
    renderPanels();
    const tools = within(panel("tool_policy.deny"));
    expect(tools.getByText("Tool deny list")).toBeInTheDocument();
    expect(tools.getByText("shell")).toBeInTheDocument();
    expect(tools.getByText("fs_write")).toBeInTheDocument();
    const models = within(panel("managed_models.deny_models"));
    expect(models.getByText("Denied models")).toBeInTheDocument();
    expect(models.getByText("gpt-4o")).toBeInTheDocument();
    const vendors = within(panel("managed_models.deny_vendors"));
    expect(vendors.getByText("Denied vendors")).toBeInTheDocument();
    expect(vendors.getByText("acme")).toBeInTheDocument();
  });

  it("shows the tool policy state as read-only context and says the list also appears in Org config", () => {
    renderPanels();
    const tools = panel("tool_policy.deny");
    expect(within(tools).getByTestId("tool-policy-state")).toHaveTextContent(
      /Tool policy is on.*Default action: reject/s,
    );
    expect(tools).toHaveTextContent(/Org config > Security/);
  });

  it("shows an empty state for each list with no entries", () => {
    h.config = { tool_policy: { enabled: false } };
    renderPanels();
    expect(screen.getByText("No denied tools")).toBeInTheDocument();
    expect(screen.getByText("No denied models")).toBeInTheDocument();
    expect(screen.getByText("No denied vendors")).toBeInTheDocument();
  });

  it("shows a skeleton while the config loads and an error when it cannot be read", () => {
    h.isLoading = true;
    const { unmount } = renderPanels();
    expect(screen.getByTestId("deny-lists-loading")).toBeInTheDocument();
    unmount();
    h.isLoading = false;
    h.error = new Error("boom");
    renderPanels();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Couldn't read the deny lists.",
    );
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
  });

  it("adds a tool with a merge patch of the tool_policy deny list only", async () => {
    const user = userEvent.setup();
    renderPanels();
    const tools = within(panel("tool_policy.deny"));
    await user.type(tools.getByLabelText("Add a tool name"), "net_fetch");
    await user.click(tools.getByRole("button", { name: "Add" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [url, body] = axios.post.mock.calls[0];
    expect(url).toBe("/agentcc/gateways/gw-1/update-config/");
    expect(body).toEqual({
      tool_policy: { deny: ["shell", "fs_write", "net_fetch"] },
    });
    expect(JSON.stringify(body)).not.toContain("allow");
    expect(JSON.stringify(body)).not.toContain("default_action");
  });

  it("adds a model with Enter and sends only deny_models", async () => {
    const user = userEvent.setup();
    renderPanels();
    const models = within(panel("managed_models.deny_models"));
    await user.type(models.getByLabelText("Add a model"), "claude-*{Enter}");
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).toEqual({
      managed_models: { deny_models: ["gpt-4o", "claude-*"] },
    });
  });

  it("adds a vendor to a list that does not exist yet", async () => {
    h.config = { managed_models: { enabled: true } };
    const user = userEvent.setup();
    renderPanels();
    const vendors = within(panel("managed_models.deny_vendors"));
    await user.type(vendors.getByLabelText("Add a vendor"), "acme");
    await user.click(vendors.getByRole("button", { name: "Add" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).toEqual({
      managed_models: { deny_vendors: ["acme"] },
    });
  });

  it("edits an entry in place and saves the renamed list", async () => {
    const user = userEvent.setup();
    renderPanels();
    const tools = within(panel("tool_policy.deny"));
    await user.click(tools.getByRole("button", { name: "Edit shell" }));
    const field = tools.getByLabelText("Edit tool name");
    expect(field).toHaveValue("shell");
    await user.clear(field);
    await user.type(field, "bash");
    await user.click(tools.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).toEqual({
      tool_policy: { deny: ["bash", "fs_write"] },
    });
  });

  it("removes an entry after a confirmation", async () => {
    const user = userEvent.setup();
    renderPanels();
    const vendors = within(panel("managed_models.deny_vendors"));
    await user.click(vendors.getByRole("button", { name: "Remove acme" }));
    expect(axios.post).not.toHaveBeenCalled();
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Remove acme?");
    await user.click(within(dialog).getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).toEqual({
      managed_models: { deny_vendors: [] },
    });
  });

  it("does not remove an entry when the confirmation is cancelled", async () => {
    const user = userEvent.setup();
    renderPanels();
    await user.click(screen.getByRole("button", { name: "Remove gpt-4o" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(axios.post).not.toHaveBeenCalled();
  });

  it.each([
    ["a blank entry", "  ", "Enter a tool name."],
    ["a duplicate", "shell", "shell is already in the list."],
    ["a name with spaces", "my tool", "A tool name can't contain spaces."],
  ])(
    "refuses %s with a message and sends nothing",
    async (_, text, message) => {
      const user = userEvent.setup();
      renderPanels();
      const tools = within(panel("tool_policy.deny"));
      await user.type(tools.getByLabelText("Add a tool name"), text);
      await user.click(tools.getByRole("button", { name: "Add" }));
      expect(tools.getByText(message)).toBeInTheDocument();
      expect(axios.post).not.toHaveBeenCalled();
    },
  );

  it("refuses an edit that duplicates another entry", async () => {
    const user = userEvent.setup();
    renderPanels();
    const tools = within(panel("tool_policy.deny"));
    await user.click(tools.getByRole("button", { name: "Edit shell" }));
    const field = tools.getByLabelText("Edit tool name");
    await user.clear(field);
    await user.type(field, "fs_write");
    await user.click(tools.getByRole("button", { name: "Save" }));
    expect(
      tools.getByText("fs_write is already in the list."),
    ).toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("shows a member the entries read-only and who can change them", () => {
    h.orgLevel = 3;
    renderPanels();
    expect(screen.getByText("shell")).toBeInTheDocument();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Add" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Edit / })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Remove / })).toBeNull();
    expect(
      within(panel("tool_policy.deny")).getByText(
        "Only an Owner or Admin can change the tool deny list, in Gateway > Settings > Deny rules. Ask an Owner or Admin of this organization.",
      ),
    ).toBeInTheDocument();
  });

  it("highlights the list named in the refusal and none of the others", () => {
    renderPanels({ focusList: "managed_models.deny_models" });
    expect(panel("managed_models.deny_models")).toHaveAttribute(
      "data-highlighted",
      "true",
    );
    expect(panel("tool_policy.deny")).not.toHaveAttribute("data-highlighted");
    expect(panel("managed_models.deny_vendors")).not.toHaveAttribute(
      "data-highlighted",
    );
    expect(
      within(panel("managed_models.deny_models")).getByText(
        "Named in the refusal",
      ),
    ).toBeInTheDocument();
  });

  it("highlights the entry named in the refusal", () => {
    renderPanels({ focusList: "tool_policy.deny", focusItem: "fs_write" });
    const chip = screen.getByTestId("deny-chip-tool_policy.deny-fs_write");
    expect(chip).toHaveAttribute("data-highlighted", "true");
    expect(chip).toHaveAttribute("aria-current", "true");
    expect(
      screen.getByTestId("deny-chip-tool_policy.deny-shell"),
    ).not.toHaveAttribute("data-highlighted");
  });

  it("highlights the list but no entry when the named entry is not present", () => {
    renderPanels({ focusList: "tool_policy.deny", focusItem: "gone" });
    expect(panel("tool_policy.deny")).toHaveAttribute(
      "data-highlighted",
      "true",
    );
    expect(
      screen.getByTestId("deny-chip-tool_policy.deny-shell"),
    ).not.toHaveAttribute("data-highlighted");
  });

  describe("when someone else changes the list during an edit", () => {
    const listed = (version, deny) => ({
      ...STORED,
      version,
      tool_policy: { ...STORED.tool_policy, deny },
    });
    const tools = () => within(panel("tool_policy.deny"));
    const chips = () =>
      tools()
        .queryAllByTestId(/^deny-chip-/)
        .map((chip) => chip.textContent);
    const type = async (user, entry, text) => {
      await user.click(tools().getByRole("button", { name: `Edit ${entry}` }));
      const field = tools().getByLabelText(/^Edit tool/);
      await user.clear(field);
      await user.type(field, text);
    };
    const sent = () => axios.post.mock.lastCall[1];

    beforeEach(() => {
      h.config = listed(3, ["shell", "fs_write", "send_mail"]);
    });

    it("saves an edit against the list it was opened on", async () => {
      const user = userEvent.setup();
      renderPanels();
      await user.click(tools().getByRole("button", { name: "Edit fs_write" }));
      h.config = listed(4, ["fs_write", "send_mail"]);
      await user.type(tools().getByLabelText(/^Edit tool/), "_all");
      await user.click(tools().getByRole("button", { name: "Save" }));

      await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
      expect(sent()).toEqual({
        tool_policy: { deny: ["shell", "fs_write_all", "send_mail"] },
        expected_version: 3,
      });
    });

    it("saves a removal against the list it was opened on", async () => {
      const user = userEvent.setup();
      const { rerender } = renderPanels();
      await user.click(
        tools().getByRole("button", { name: "Remove fs_write" }),
      );
      h.config = listed(4, ["fs_write", "send_mail", "delete_row"]);
      rerender(panels());
      await user.click(screen.getByRole("button", { name: "Remove" }));

      await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
      expect(sent()).toEqual({
        tool_policy: { deny: ["shell", "send_mail"] },
        expected_version: 3,
      });
    });

    it("closes a refused edit, and a second try changes the right entry", async () => {
      const user = userEvent.setup();
      renderPanels();
      axios.post.mockImplementationOnce(async () => {
        h.config = listed(4, ["fs_write", "send_mail"]);
        throw Object.assign(new Error("refused"), { statusCode: 409 });
      });
      await type(user, "fs_write", "fs_all");
      await user.click(tools().getByRole("button", { name: "Save" }));
      await waitFor(() =>
        expect(tools().queryByLabelText(/^Edit tool/)).toBeNull(),
      );
      expect(chips()).toEqual(["fs_write", "send_mail"]);

      await type(user, "fs_write", "fs_all");
      await user.click(tools().getByRole("button", { name: "Save" }));
      await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(2));
      expect(sent()).toEqual({
        tool_policy: { deny: ["fs_all", "send_mail"] },
        expected_version: 4,
      });
    });

    it("locks the other entries of the section until the edit is closed", async () => {
      const user = userEvent.setup();
      const { rerender } = renderPanels();
      await user.click(tools().getByRole("button", { name: "Edit fs_write" }));
      h.config = listed(4, ["fs_write", "send_mail"]);
      rerender(panels());

      // The list on screen is the one the edit was opened on: an entry's place
      // in it is another entry in the newer list.
      expect(chips()).toEqual(["shell", "send_mail"]);
      ["Edit shell", "Remove shell", "Edit send_mail", "Add"].forEach((name) =>
        expect(tools().getByRole("button", { name })).toBeDisabled(),
      );
      await user.type(tools().getByLabelText("Add a tool name"), "x{Enter}");
      expect(
        tools().getByText("Save or cancel the open edit first."),
      ).toBeInTheDocument();
      expect(axios.post).not.toHaveBeenCalled();

      await user.click(tools().getByRole("button", { name: "Cancel" }));
      expect(chips()).toEqual(["fs_write", "send_mail"]);
      await type(user, "send_mail", "send_all");
      await user.click(tools().getByRole("button", { name: "Save" }));
      await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
      expect(sent()).toEqual({
        tool_policy: { deny: ["fs_write", "send_all"] },
        expected_version: 4,
      });
    });

    it("locks the vendors during an edit of a model, and not the tools", async () => {
      const user = userEvent.setup();
      renderPanels();
      await user.click(screen.getByRole("button", { name: "Edit gpt-4o" }));

      expect(
        screen.getByRole("button", { name: "Remove acme" }),
      ).toBeDisabled();
      expect(
        within(panel("managed_models.deny_vendors")).getByRole("button", {
          name: "Add",
        }),
      ).toBeDisabled();
      expect(tools().getByRole("button", { name: "Edit shell" })).toBeEnabled();
      expect(tools().getByRole("button", { name: "Add" })).toBeEnabled();
    });

    it("sends an edit once when Enter is pressed again during the save", async () => {
      const user = userEvent.setup();
      renderPanels();
      let finish;
      axios.post.mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      );
      await type(user, "fs_write", "fs_all{Enter}");
      const save = tools().getByRole("button", { name: "Save" });
      await waitFor(() => expect(save).toBeDisabled());
      await user.type(tools().getByLabelText(/^Edit tool/), "{Enter}");
      expect(axios.post).toHaveBeenCalledTimes(1);

      finish({ data: { result: { gateway_synced: true } } });
      await waitFor(() =>
        expect(tools().queryByLabelText(/^Edit tool/)).toBeNull(),
      );
      expect(axios.post).toHaveBeenCalledTimes(1);
    });

    it("sends an added entry once when Enter is pressed again during the save", async () => {
      const user = userEvent.setup();
      renderPanels();
      axios.post.mockImplementationOnce(() => new Promise(() => {}));
      const field = tools().getByLabelText("Add a tool name");
      await user.type(field, "net_fetch{Enter}");
      await waitFor(() =>
        expect(tools().getByRole("button", { name: "Add" })).toBeDisabled(),
      );
      await user.type(field, "{Enter}");
      expect(axios.post).toHaveBeenCalledTimes(1);
    });

    it("keeps an edit open when the save failed for another reason", async () => {
      const user = userEvent.setup();
      renderPanels();
      axios.post.mockRejectedValueOnce({ statusCode: 400, result: "Bad" });
      await type(user, "fs_write", "fs_all");
      await user.click(tools().getByRole("button", { name: "Save" }));
      await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
      expect(tools().getByLabelText(/^Edit tool/)).toHaveValue("fs_all");
    });
  });

  it("scrolls the highlighted list into view", () => {
    const scroll = vi.fn();
    const original = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scroll;
    try {
      renderPanels({ focusList: "managed_models.deny_vendors" });
      expect(scroll).toHaveBeenCalled();
    } finally {
      Element.prototype.scrollIntoView = original;
    }
  });
});
