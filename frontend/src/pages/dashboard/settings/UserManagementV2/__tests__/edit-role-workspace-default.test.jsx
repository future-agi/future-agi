/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import AllActionForm from "../AllActionForm";

// Edit role: the workspace role offered with a Member or Viewer organization role
// defaults to no more than that role, and a higher workspace role is called out.
// react-hook-form stays real; presentation, data loading and HTTP are mocked.
const fixture = vi.hoisted(() => ({
  post: vi.fn().mockResolvedValue({ data: { result: {} } }),
  queryClient: { invalidateQueries: vi.fn() },
  workspaces: [
    { id: "00000000-0000-4000-8000-00000000000a", name: "Workspace A" },
    { id: "00000000-0000-4000-8000-00000000000b", name: "Workspace B" },
  ],
}));

vi.mock("src/utils/axios", () => ({
  default: { post: fixture.post },
  endpoints: {
    rbac: { memberRoleUpdate: "/synthetic/members/role" },
    workspace: {},
  },
}));
vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => fixture.queryClient,
  useMutation: ({ mutationFn }) => ({
    mutate: (data) => {
      void mutationFn(data);
    },
    isPending: false,
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isSuccess: true }),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({ data: fixture.workspaces }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: {}, orgLevel: 15 }),
}));
vi.mock("../UserManagementStore", () => ({
  useUserManagementStore: () => ({ usersList: [] }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("../invite-links", () => ({
  InviteLinksResult: () => null,
  normalizeInvites: vi.fn(),
}));
vi.mock("src/components/ChipsInput/ChipsInput", () => ({
  default: () => null,
}));
vi.mock("src/components/show", () => ({
  ShowComponent: ({ condition, children }) => (condition ? children : null),
}));
vi.mock("../ActionForm", () => ({
  default: ({ formSection, actionButton }) => (
    <div>
      {formSection}
      {actionButton}
    </div>
  ),
}));
vi.mock("src/components/FromSearchSelectField", async () => {
  const { Controller } = await import("react-hook-form");
  return {
    FormSearchSelectFieldControl: ({
      control,
      fieldName,
      label,
      options,
      disabled,
    }) => (
      <Controller
        control={control}
        name={fieldName}
        render={({ field }) => (
          <label>
            {label}
            <select
              {...field}
              aria-label={label}
              disabled={disabled}
              value={field.value ?? ""}
              onChange={(event) => field.onChange(Number(event.target.value))}
            >
              <option value="" />
              {options.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
        )}
      />
    ),
  };
});
vi.mock("@mui/material", () => ({
  alpha: (color) => color,
  useTheme: () => ({ palette: { primary: { main: "blue", dark: "navy" } } }),
  Box: ({ children }) => <div>{children}</div>,
  Typography: ({ children }) => <p>{children}</p>,
  Button: ({ children, onClick }) => (
    <button onClick={onClick}>{children}</button>
  ),
  Chip: ({ label }) => <span>{label}</span>,
  TextField: ({ helperText }) =>
    helperText ? <span role="alert">{helperText}</span> : null,
  Autocomplete: ({ options, value, onChange, getOptionLabel, renderInput }) => {
    const input = renderInput({});
    return (
      <div>
        <select
          multiple
          aria-label={input.props.label}
          value={value.map((option) => option.id)}
          onChange={(event) =>
            onChange(
              event,
              Array.from(event.target.selectedOptions, (selected) =>
                options.find((option) => option.id === selected.value),
              ),
            )
          }
        >
          {options.map((option) => (
            <option key={option.id} value={option.id}>
              {getOptionLabel(option)}
            </option>
          ))}
        </select>
        {input}
      </div>
    );
  },
}));
vi.mock("@mui/lab", () => ({
  LoadingButton: ({ children, onClick, disabled }) => (
    <button onClick={onClick} disabled={disabled}>
      {children}
    </button>
  ),
}));

const [A, B] = fixture.workspaces.map((workspace) => workspace.id);
const C = "00000000-0000-4000-8000-00000000000c";
const NOTE = /can still make changes/i;
const MIXED = /differs between workspaces/i;

function person(orgLevel, wsLevel) {
  return {
    id: "00000000-0000-4000-8000-000000000001",
    type: "member",
    status: "Active",
    org_level: orgLevel,
    ws_level: wsLevel,
  };
}

// A row of the organization's member list (_get_members in
// accounts/views/rbac_views.py): `levels` maps a workspace id to the role there.
function memberRow(orgLevel, levels) {
  return {
    ...person(orgLevel, Math.max(...Object.values(levels))),
    name: "Sam Rivera",
    email: "sam.rivera@example.test",
    workspaces: Object.entries(levels).map(([id, level]) => ({
      workspace_id: id,
      workspace_name: `Workspace ${id.slice(-1).toUpperCase()}`,
      ws_level: level,
      ws_role: {
        15: "Workspace Admin",
        8: "Workspace Admin",
        3: "Workspace Member",
        1: "Workspace Viewer",
      }[level],
    })),
  };
}

function mount(userData, props) {
  return render(
    <AllActionForm
      openActionForm={{ action: "edit-role" }}
      onClose={vi.fn()}
      userData={userData}
      {...props}
    />,
  );
}

function pick(label, value) {
  fireEvent.change(screen.getByLabelText(label), {
    target: { value: String(value) },
  });
}

function selectWorkspaces(ids) {
  const select = screen.getByLabelText("Workspaces");
  for (const option of select.options)
    option.selected = ids.includes(option.value);
  fireEvent.change(select);
}

async function submittedPayload() {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Update" }));
  });
  await waitFor(() => expect(fixture.post).toHaveBeenCalledTimes(1));
  expect(fixture.post.mock.calls[0][0]).toBe("/synthetic/members/role");
  return fixture.post.mock.calls[0][1];
}

beforeEach(() => {
  vi.clearAllMocks();
});
afterEach(cleanup);

describe("Edit role: workspace role default follows the organization role", () => {
  it("sends Workspace Viewer when a Member is made a Viewer with the defaults", async () => {
    mount(person(3, 3));
    pick("Organization role", 1);
    expect(screen.getByLabelText("Workspace role").value).toBe("1");
    selectWorkspaces([A]);
    expect(screen.queryByText(NOTE)).toBeNull();

    const payload = await submittedPayload();

    expect(payload).toEqual({
      user_id: person(3, 3).id,
      org_level: 1,
      workspace_access: [{ workspace_id: A, level: 1 }],
    });
  });

  it("opens a Viewer with Workspace Viewer selected", () => {
    mount(person(1, 1));

    expect(screen.getByLabelText("Workspace role").value).toBe("1");
    expect(screen.queryByText(NOTE)).toBeNull();
  });

  it("says a Viewer can still make changes when a higher workspace role is picked", async () => {
    mount(person(3, 3));
    pick("Organization role", 1);
    pick("Workspace role", 3);
    selectWorkspaces([A]);

    expect(screen.getByText(NOTE)).toBeTruthy();
    const payload = await submittedPayload();
    expect(payload.workspace_access).toEqual([{ workspace_id: A, level: 3 }]);
  });

  it("keeps Workspace Member for a Member, with no note", async () => {
    mount(person(1, 1));
    pick("Organization role", 3);
    expect(screen.getByLabelText("Workspace role").value).toBe("3");
    selectWorkspaces([A]);
    expect(screen.queryByText(NOTE)).toBeNull();

    const payload = await submittedPayload();

    expect(payload).toEqual({
      user_id: person(1, 1).id,
      org_level: 3,
      workspace_access: [{ workspace_id: A, level: 3 }],
    });
  });

  it("drops the note again when the workspace role comes back down", () => {
    mount(person(1, 1));
    pick("Workspace role", 3);
    expect(screen.getByText(NOTE)).toBeTruthy();

    pick("Workspace role", 1);

    expect(screen.queryByText(NOTE)).toBeNull();
  });
});

describe("Edit role: the form starts with the access the person has", () => {
  const { id: user_id } = person(3, 3);
  const chosenWorkspaces = () => {
    const { selectedOptions } = screen.getByLabelText("Workspaces");
    return Array.from(selectedOptions, (option) => option.value);
  };

  it("shows the person's workspaces and role, and changes nothing by itself", async () => {
    mount(memberRow(3, { [A]: 8, [B]: 8 }));

    expect(chosenWorkspaces()).toEqual([A, B]);
    expect(screen.getByLabelText("Workspace role").value).toBe("8");
    // Without workspace_access the server leaves every workspace as it is.
    expect(await submittedPayload()).toEqual({ user_id, org_level: 3 });
  });

  it("keeps every workspace when only the organization role changes", async () => {
    mount(memberRow(3, { [A]: 3, [B]: 3 }));
    pick("Organization role", 1);

    expect(await submittedPayload()).toEqual({
      user_id,
      org_level: 1,
      workspace_access: [
        { workspace_id: A, level: 1 },
        { workspace_id: B, level: 1 },
      ],
    });
  });

  it("puts the person's workspace role back with their organization role", async () => {
    mount(memberRow(3, { [A]: 8 }));
    pick("Organization role", 1);
    expect(screen.getByLabelText("Workspace role").value).toBe("1");

    pick("Organization role", 3);

    expect(screen.getByLabelText("Workspace role").value).toBe("8");
    expect(await submittedPayload()).toEqual({ user_id, org_level: 3 });
  });

  it("leaves each workspace its own role when one is added", async () => {
    // C is beyond the first page of the workspace list.
    mount(memberRow(3, { [A]: 8, [C]: 1 }));
    expect(chosenWorkspaces()).toEqual([A, C]);
    expect(screen.getByLabelText("Workspace role").value).toBe("");
    expect(screen.getByText(MIXED)).toBeTruthy();
    selectWorkspaces([A, B, C]);

    expect((await submittedPayload()).workspace_access).toEqual([
      { workspace_id: A, level: 8 },
      { workspace_id: B, level: 3 },
      { workspace_id: C, level: 1 },
    ]);
  });

  it("applies one picked role to every workspace", async () => {
    mount(memberRow(3, { [A]: 8, [B]: 1 }));
    pick("Workspace role", 3);
    expect(screen.queryByText(MIXED)).toBeNull();

    expect((await submittedPayload()).workspace_access).toEqual([
      { workspace_id: A, level: 3 },
      { workspace_id: B, level: 3 },
    ]);
  });

  it("removes only the workspace that was taken out", async () => {
    mount(memberRow(3, { [A]: 8, [B]: 1 }));
    selectWorkspaces([A]);

    expect((await submittedPayload()).workspace_access).toEqual([
      { workspace_id: A, level: 8 },
    ]);
  });

  it("asks which workspaces a demoted Admin keeps", async () => {
    mount(memberRow(8, { [A]: 8, [B]: 8 }));
    pick("Organization role", 3);
    expect(chosenWorkspaces()).toEqual([]);
    expect(screen.getByText(/lose access to every workspace/i)).toBeTruthy();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Update" }));
    });

    expect(screen.getByRole("alert").textContent).toBe(
      "Please select at least one workspace",
    );
    expect(fixture.post).not.toHaveBeenCalled();
  });

  it("shows and sends an Admin's old workspace level (15) as Workspace Admin", async () => {
    mount(memberRow(8, { [A]: 15 }), { workspaceId: A });
    expect(screen.getByLabelText("Workspace role").value).toBe("8");

    expect(await submittedPayload()).toEqual({
      user_id,
      org_level: 8,
      ws_level: 8,
      workspace_id: A,
    });
  });

  it("offers a renamed workspace under its new name", () => {
    fixture.workspaces[0].display_name = "Renamed A";
    try {
      mount(memberRow(3, { [A]: 3 }));
      expect(screen.getByRole("option", { name: "Renamed A" })).toBeTruthy();
      expect(screen.queryByRole("option", { name: "Workspace A" })).toBeNull();
    } finally {
      delete fixture.workspaces[0].display_name;
    }
  });
});
