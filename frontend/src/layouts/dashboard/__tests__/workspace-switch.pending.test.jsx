import React, { useRef, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import {
  WorkspaceProvider,
  readSessionWorkspace,
  writeSessionWorkspace,
} from "src/contexts/WorkspaceContext";
import { SS_KEY_ORG_ID } from "src/utils/sessionKeys";
import { PENDING_SAVE_TIMEOUT_MS } from "src/sections/gateway/hooks/usePendingSave";
import SelectWorkspace from "../WorkspaceSwitcher/SelectWorkspace";

const h = vi.hoisted(() => ({
  post: vi.fn(),
  assign: vi.fn(),
  headers: {},
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: null, authenticated: false, loading: true }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "o1", orgLevel: 8 }),
}));
vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({
    data: [
      { id: "w1", display_name: "Production" },
      { id: "w2", display_name: "Staging" },
      { id: "w3", display_name: "Growth experiments" },
    ],
    isPending: false,
  }),
}));
vi.mock("@tanstack/react-query", () => ({
  useMutation: ({ mutationFn, onSuccess, onError }) => ({
    mutate: (id) =>
      mutationFn(id).then((result) => onSuccess(result, id), onError),
    isPending: false,
  }),
}));
vi.mock("src/utils/axios", () => ({
  default: { defaults: { headers: { common: h.headers } }, post: h.post },
  endpoints: { workspaces: { switch: "/workspaces/switch/" } },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/Mixpanel", () => ({ Events: {}, trackEvent: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));

const realLocation = window.location;
const path = "/dashboard/gateway/keys";

beforeEach(() => {
  sessionStorage.clear();
  sessionStorage.setItem(SS_KEY_ORG_ID, "o1");
  writeSessionWorkspace({
    id: "w1",
    orgId: "o1",
    displayName: "Production",
    wsLevel: 8,
  });
  h.post.mockReset();
  h.assign.mockClear();
  Object.defineProperty(window, "location", {
    configurable: true,
    writable: true,
    value: {
      assign: h.assign,
      pathname: path,
      href: `${realLocation.origin}${path}`,
    },
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  Object.defineProperty(window, "location", {
    configurable: true,
    writable: true,
    value: realLocation,
  });
  sessionStorage.clear();
});

function WorkspacePicker() {
  const [open, setOpen] = useState(false);
  const [anchor, setAnchor] = useState(null);
  const hoverTimeout = useRef(null);
  return (
    <>
      <button ref={setAnchor} onClick={() => setOpen(!open)}>
        Workspace choices
      </button>
      <SelectWorkspace
        open={open}
        anchorEl={anchor}
        setOpen={setOpen}
        autoFocus
        openedByTouch
        ref={hoverTimeout}
      />
    </>
  );
}

const group = () => screen.queryByRole("group", { name: "Workspaces" });
const list = () => within(screen.getByRole("group", { name: "Workspaces" }));
const pick = (name) => fireEvent.click(list().getByRole("button", { name }));
const requested = () =>
  h.post.mock.calls.map(([, body]) => body.new_workspace_id);

function openWorkspaces() {
  if (!group())
    fireEvent.click(screen.getByRole("button", { name: "Workspace choices" }));
}

function mount() {
  render(
    <MemoryRouter initialEntries={[path]}>
      <WorkspaceProvider>
        <WorkspacePicker />
      </WorkspaceProvider>
    </MemoryRouter>,
  );
  openWorkspaces();
}

function deferReply() {
  let resolve;
  h.post.mockImplementationOnce(
    () =>
      new Promise((done) => {
        resolve = done;
      }),
  );
  return (id, name) =>
    act(async () =>
      resolve({
        data: {
          workspace: { id, name, display_name: name },
          user_role: "Member",
        },
      }),
    );
}

describe("workspace selection", () => {
  it("shows the pending choice and does not send a second switch", async () => {
    const finish = deferReply();
    deferReply();
    mount();
    pick("Staging");
    openWorkspaces();
    pick("Growth experiments");

    expect(requested()).toEqual(["w2"]);
    expect(list().getByRole("status")).toHaveTextContent(
      "Switching to Staging…",
    );
    expect(
      list().getByRole("button", { name: "Growth experiments" }),
    ).toBeDisabled();
    await finish("w2", "Staging");
    expect(readSessionWorkspace().id).toBe("w2");
    expect(h.assign).toHaveBeenCalledExactlyOnceWith("/dashboard/gateway");
  });

  it("lets you retry a switch that did not reply and ignores the older reply", async () => {
    vi.useFakeTimers();
    const finishFirst = deferReply();
    const finishRetry = deferReply();
    mount();
    pick("Staging");
    openWorkspaces();
    act(() => vi.advanceTimersByTime(PENDING_SAVE_TIMEOUT_MS));

    expect(list().getByRole("alert")).toHaveTextContent(
      "The server did not reply.",
    );
    expect(
      list().getByRole("button", { name: "Growth experiments" }),
    ).toBeEnabled();
    pick("Try again");
    expect(requested()).toEqual(["w2", "w2"]);
    await finishFirst("w2", "Older name");
    expect(list().getByRole("status")).toHaveTextContent(
      "Switching to Staging…",
    );
    expect(readSessionWorkspace().id).toBe("w1");
    expect(h.assign).not.toHaveBeenCalled();

    await finishRetry("w2", "Staging");
    expect(readSessionWorkspace()).toMatchObject({
      id: "w2",
      displayName: "Staging",
      role: "Member",
      orgId: "o1",
      wsLevel: 8,
    });
    expect(h.headers["X-Workspace-Id"]).toBe("w2");
    expect(h.assign).toHaveBeenCalledExactlyOnceWith("/dashboard/gateway");
  });

  it("does not apply an old reply after closing and choosing a different workspace", async () => {
    const finishFirst = deferReply();
    const finishSecond = deferReply();
    mount();
    pick("Staging");
    if (group()) fireEvent.keyDown(document.activeElement, { key: "Escape" });
    expect(group()).not.toBeInTheDocument();

    openWorkspaces();
    pick("Growth experiments");
    await finishSecond("w3", "Growth experiments");
    await finishFirst("w2", "Staging");

    expect(h.assign).toHaveBeenCalledExactlyOnceWith("/dashboard/gateway");
    expect(readSessionWorkspace().id).toBe("w3");
    expect(h.headers["X-Workspace-Id"]).toBe("w3");
  });
});
