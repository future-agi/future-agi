/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { endpoints } from "src/utils/axios";
import { useUserManagementStore } from "../UserManagementStore";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
  orgLevel: 15,
}));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: mocks.get, post: mocks.post },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: mocks.enqueueSnackbar,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { email: "owner@example.test", organization_role: "Owner" },
    orgLevel: mocks.orgLevel,
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isSuccess: true }),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({
    data: [
      { id: "ws-1", name: "Alpha Workspace" },
      { id: "ws-2", name: "Beta Workspace" },
    ],
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/FromSearchSelectField", async () => {
  const { Controller } = await import("react-hook-form");
  return {
    FormSearchSelectFieldControl: ({
      control,
      fieldName,
      label,
      options,
      disabled,
      defaultValue = "",
    }) => (
      <Controller
        control={control}
        name={fieldName}
        defaultValue={defaultValue}
        render={({ field }) => (
          <label>
            {label}
            <select
              {...field}
              aria-label={label}
              disabled={disabled}
              value={field.value ?? ""}
              onChange={(event) => {
                const raw = event.target.value;
                field.onChange(raw === "" ? "" : Number(raw));
              }}
            >
              <option value="">Select</option>
              {(options || []).map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </label>
        )}
      />
    ),
  };
});

import AllActionForm from "../AllActionForm";

const renderInviteModal = (props = {}) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AllActionForm
        openActionForm={{ action: "invite-user" }}
        onClose={vi.fn()}
        workspaceId="ws-1"
        {...props}
      />
    </QueryClientProvider>,
  );

describe("invite modal existing org member UX and already_members toasts", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.orgLevel = 15;
    useUserManagementStore.setState({
      usersList: [
        {
          id: "u-1",
          email: "alice@example.test",
          org_level: 3,
          org_role: "Member",
          status: "Active",
          type: "member",
        },
        {
          id: "inv-1",
          email: "pending@example.test",
          org_level: 1,
          org_role: "Viewer",
          status: "Pending",
          type: "invite",
        },
      ],
    });
  });

  it("shows existing-member hint, hides org role selector, preserves workspaces, and toasts already_members", async () => {
    const user = userEvent.setup();
    mocks.post.mockResolvedValueOnce({
      data: {
        result: {
          invited: [],
          already_members: ["alice@example.test"],
        },
      },
    });

    renderInviteModal();

    expect(screen.getByLabelText("Organization role")).toBeInTheDocument();

    const emailInput = await screen.findByPlaceholderText(
      "Emails, comma separated",
    );
    await user.type(emailInput, "ALICE@example.test,");

    expect(screen.getByText("Already in org as Member")).toBeInTheDocument();
    expect(
      screen.queryByLabelText("Organization role"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByTestId("existing-org-role-unchanged-note"),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(/Workspaces/i)).toBeInTheDocument();

    const sendButton = screen.getByRole("button", { name: "Send Invite" });
    await waitFor(() => expect(sendButton).toBeEnabled());
    await user.click(sendButton);

    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
    expect(mocks.post).toHaveBeenCalledWith(endpoints.rbac.inviteCreate, {
      emails: ["alice@example.test"],
      org_level: 1,
      workspace_access: [{ workspace_id: "ws-1", level: 3 }],
    });

    expect(mocks.enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "Added 1 existing member to selected workspace(s)",
      { variant: "success" },
    );
  });

  it("keeps org role selector for mixed batches and shows separate toasts for invited and already_members", async () => {
    const user = userEvent.setup();
    mocks.post.mockResolvedValueOnce({
      data: {
        result: {
          invited: ["newuser@example.test"],
          already_members: ["alice@example.test"],
        },
      },
    });

    renderInviteModal();

    const emailInput = await screen.findByPlaceholderText(
      "Emails, comma separated",
    );
    await user.type(emailInput, "alice@example.test,newuser@example.test,");

    expect(screen.getByText("Already in org as Member")).toBeInTheDocument();
    const orgRoleSelect = screen.getByLabelText("Organization role");
    expect(orgRoleSelect).toBeInTheDocument();

    await user.selectOptions(orgRoleSelect, "3");

    const sendButton = screen.getByRole("button", { name: "Send Invite" });
    await waitFor(() => expect(sendButton).toBeEnabled());
    await user.click(sendButton);

    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "Successfully invited 1 user(s)",
      { variant: "success" },
    );
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "Added 1 existing member to selected workspace(s)",
      { variant: "success" },
    );
  });

  it("says an Admin invite leaves the existing member on the list as they are", async () => {
    const user = userEvent.setup();
    mocks.post.mockResolvedValueOnce({
      data: {
        result: {
          invited: ["newadmin@example.test"],
          already_members: ["alice@example.test"],
        },
      },
    });

    renderInviteModal();

    await user.type(
      await screen.findByPlaceholderText("Emails, comma separated"),
      "alice@example.test,newadmin@example.test,",
    );
    await user.selectOptions(screen.getByLabelText("Organization role"), "8");

    expect(
      screen.getByTestId("existing-org-role-unchanged-note"),
    ).toHaveTextContent(
      "Existing organization members keep their current organization role.",
    );

    const sendButton = screen.getByRole("button", { name: "Send Invite" });
    await waitFor(() => expect(sendButton).toBeEnabled());
    await user.click(sendButton);

    await waitFor(() => expect(mocks.enqueueSnackbar).toHaveBeenCalledTimes(2));
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "Successfully invited 1 user(s)",
      { variant: "success" },
    );
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "1 person is already in this organization. Their role has not changed.",
      { variant: "info" },
    );
  });

  it("still blocks emails with an existing pending invitation", async () => {
    const user = userEvent.setup();
    renderInviteModal();

    await user.selectOptions(screen.getByLabelText("Organization role"), "3");

    const emailInput = await screen.findByPlaceholderText(
      "Emails, comma separated",
    );
    await user.type(emailInput, "pending@example.test,");

    const sendButton = screen.getByRole("button", { name: "Send Invite" });
    expect(sendButton).toBeDisabled();
    expect(
      screen.queryByTestId("existing-org-members-hints"),
    ).not.toBeInTheDocument();
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("allows deactivated members to be submitted so the backend can handle them", async () => {
    const user = userEvent.setup();
    useUserManagementStore.setState({
      usersList: [
        {
          id: "u-deact",
          email: "deactivated@example.test",
          org_level: 3,
          org_role: "Member",
          status: "Deactivated",
          type: "member",
        },
      ],
    });
    mocks.post.mockResolvedValueOnce({
      data: {
        result: {
          invited: [],
          already_members: [],
          errors: ["deactivated@example.test is deactivated; reactivate them instead."],
        },
      },
    });

    renderInviteModal();

    await user.selectOptions(screen.getByLabelText("Organization role"), "3");
    const emailInput = await screen.findByPlaceholderText(
      "Emails, comma separated",
    );
    await user.type(emailInput, "deactivated@example.test,");

    expect(
      screen.queryByTestId("existing-org-members-hints"),
    ).not.toBeInTheDocument();

    const sendButton = screen.getByRole("button", { name: "Send Invite" });
    await waitFor(() => expect(sendButton).toBeEnabled());
    await user.click(sendButton);

    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "deactivated@example.test is deactivated; reactivate them instead.",
      { variant: "error" },
    );
  });
});

describe("invite modal keeps the workspace role an existing member has", () => {
  const VIEWER = {
    id: "u-2",
    email: "bob@example.test",
    org_level: 1,
    org_role: "Viewer",
    status: "Active",
    type: "member",
    workspaces: [
      {
        workspace_id: "ws-1",
        workspace_name: "Alpha Workspace",
        ws_level: 1,
        ws_role: "Workspace Viewer",
      },
    ],
  };
  const MEMBER = {
    id: "u-1",
    email: "alice@example.test",
    org_level: 3,
    org_role: "Member",
    status: "Active",
    type: "member",
    workspaces: [],
  };

  const addEmails = async (user, emails) =>
    user.type(
      await screen.findByPlaceholderText("Emails, comma separated"),
      emails,
    );
  const expectWorkspaceRole = (value) =>
    waitFor(() =>
      expect(screen.getByLabelText("Workspace role")).toHaveValue(value),
    );
  const send = async (user) => {
    const sendButton = screen.getByRole("button", { name: "Send Invite" });
    await waitFor(() => expect(sendButton).toBeEnabled());
    await user.click(sendButton);
    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
    return mocks.post.mock.calls[0][1];
  };

  beforeEach(() => {
    vi.clearAllMocks();
    mocks.orgLevel = 15;
    useUserManagementStore.setState({ usersList: [VIEWER, MEMBER] });
    mocks.post.mockResolvedValue({
      data: { result: { invited: [], already_members: [VIEWER.email] } },
    });
  });

  it("offers no workspace role and sends the one they have for a workspace they are in", async () => {
    const user = userEvent.setup();
    renderInviteModal();

    await addEmails(user, "bob@example.test,");

    expect(
      screen.getByText("Workspace Viewer in Alpha Workspace"),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Workspace role")).not.toBeInTheDocument();
    expect(
      screen.getByTestId("existing-org-role-unchanged-note"),
    ).toHaveTextContent(
      "Everyone listed is already in the selected workspaces and keeps the role they have there.",
    );
    expect(
      screen.queryByTestId("existing-member-role-note"),
    ).not.toBeInTheDocument();

    const payload = await send(user);

    expect(payload).toEqual({
      emails: ["bob@example.test"],
      org_level: 1,
      workspace_access: [{ workspace_id: "ws-1", level: 1 }],
    });
    expect(mocks.enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "1 person is already in the selected workspace(s). Their workspace role has not changed.",
      { variant: "info" },
    );
  });

  it("reads the role from the list of one workspace's members", async () => {
    const user = userEvent.setup();
    const { workspaces: _workspaces, ...row } = VIEWER;
    useUserManagementStore.setState({
      usersList: [{ ...row, ws_level: 1, ws_role: "Workspace Viewer" }],
    });
    renderInviteModal();

    await addEmails(user, "bob@example.test,");

    expect(
      screen.getByText("Workspace Viewer in Alpha Workspace"),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Workspace role")).not.toBeInTheDocument();

    const payload = await send(user);

    expect(payload.workspace_access).toEqual([
      { workspace_id: "ws-1", level: 1 },
    ]);
  });

  it.each([
    [
      "Admin",
      8,
      {
        workspaces: [
          {
            workspace_id: "ws-1",
            workspace_name: "Alpha Workspace",
            ws_level: 8,
            ws_role: "Workspace Admin",
            auto_access: true,
          },
        ],
      },
    ],
    // As the list of one workspace's members returns the row.
    [
      "Owner",
      15,
      { ws_level: 8, ws_role: "Workspace Admin", auto_access: true },
    ],
  ])(
    "treats an organization %s as already in the workspace",
    async (orgRole, orgLevel, access) => {
      const user = userEvent.setup();
      useUserManagementStore.setState({
        usersList: [
          {
            id: "u-3",
            email: "carol@example.test",
            org_level: orgLevel,
            org_role: orgRole,
            status: "Active",
            type: "member",
            ...access,
          },
        ],
      });
      mocks.post.mockResolvedValue({
        data: {
          result: { invited: [], already_members: ["carol@example.test"] },
        },
      });
      renderInviteModal();

      await addEmails(user, "carol@example.test,");

      expect(
        screen.getByText("Workspace Admin in Alpha Workspace"),
      ).toBeInTheDocument();
      expect(screen.queryByLabelText("Workspace role")).not.toBeInTheDocument();
      expect(
        screen.getByTestId("existing-org-role-unchanged-note"),
      ).toHaveTextContent(
        "Everyone listed is already in the selected workspaces and keeps the role they have there.",
      );

      const payload = await send(user);

      expect(payload.workspace_access).toEqual([
        { workspace_id: "ws-1", level: 8 },
      ]);
      expect(mocks.enqueueSnackbar).toHaveBeenCalledTimes(1);
      expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
        "1 person is already in the selected workspace(s). Their workspace role has not changed.",
        { variant: "info" },
      );
    },
  );

  it("does not claim an existing member it has not loaded was added", async () => {
    const user = userEvent.setup();
    useUserManagementStore.setState({ usersList: [] });
    renderInviteModal();

    await addEmails(user, "bob@example.test,");
    await user.selectOptions(screen.getByLabelText("Organization role"), "1");
    await send(user);

    expect(mocks.enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "1 existing member has access to the selected workspace(s). A role they already had there has not changed.",
      { variant: "success" },
    );
  });

  it("starts an organization Viewer from Workspace Viewer in another workspace", async () => {
    const user = userEvent.setup();
    renderInviteModal({ workspaceId: "ws-2" });

    await addEmails(user, "bob@example.test,");

    await expectWorkspaceRole("1");
    expect(
      screen.queryByTestId("existing-member-role-note"),
    ).not.toBeInTheDocument();

    const payload = await send(user);

    expect(payload.workspace_access).toEqual([
      { workspace_id: "ws-2", level: 1 },
    ]);
    expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
      "Added 1 existing member to selected workspace(s)",
      { variant: "success" },
    );
  });

  it("says so when the picked role gives more than their organization role", async () => {
    const user = userEvent.setup();
    renderInviteModal({ workspaceId: "ws-2" });

    await addEmails(user, "bob@example.test,");
    await user.selectOptions(screen.getByLabelText("Workspace role"), "3");

    expect(screen.getByTestId("existing-member-role-note")).toHaveTextContent(
      "bob@example.test (Viewer) will have Workspace Member permissions in the workspaces they are added to.",
    );

    const payload = await send(user);

    expect(payload.workspace_access).toEqual([
      { workspace_id: "ws-2", level: 3 },
    ]);
  });

  it("uses the picked role only for the workspace they are added to", async () => {
    const user = userEvent.setup();
    renderInviteModal();

    await addEmails(user, "bob@example.test,");
    await user.click(screen.getByLabelText(/Workspaces/i));
    await user.click(
      await screen.findByRole("option", { name: "Beta Workspace" }),
    );
    await user.selectOptions(
      await screen.findByLabelText("Workspace role"),
      "3",
    );

    const payload = await send(user);

    expect(payload.workspace_access).toEqual([
      { workspace_id: "ws-1", level: 1 },
      { workspace_id: "ws-2", level: 3 },
    ]);
  });

  it("starts from the lowest role on a list of existing members", async () => {
    const user = userEvent.setup();
    renderInviteModal({ workspaceId: "ws-2" });

    // The placeholder goes once an address is added, so keep the input itself.
    const input = await screen.findByPlaceholderText("Emails, comma separated");
    await user.type(input, "alice@example.test,");
    await expectWorkspaceRole("3");

    await user.type(input, "bob@example.test,");
    await expectWorkspaceRole("1");
  });

  it("names the existing Viewer when a new Member is invited with them", async () => {
    const user = userEvent.setup();
    renderInviteModal({ workspaceId: "ws-2" });

    await addEmails(user, "bob@example.test,newuser@example.test,");
    await user.selectOptions(screen.getByLabelText("Organization role"), "3");

    await expectWorkspaceRole("3");
    expect(screen.getByTestId("existing-member-role-note")).toHaveTextContent(
      "bob@example.test (Viewer)",
    );
    expect(
      screen.queryByTestId("invite-role-elevation-warning"),
    ).not.toBeInTheDocument();
  });
});
