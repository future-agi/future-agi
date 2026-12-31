// Share › Public link under the workspace policy (W4-6, A3; review fixes 1
// and 5): an admin always sees an active link with Turn off, also while the
// policy is off, and the expiry choices are the server's.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import useDataGridLayout from "src/sections/develop-detail/DataTab/DataGrid/useDataGridLayout";

const http = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: http.get } };
});

const state = vi.hoisted(() => ({
  policy: null,
  links: [],
  revoke: vi.fn(),
  create: vi.fn(),
  reissue: vi.fn(),
  linksArgs: [],
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws1" }),
}));
vi.mock("src/api/develop/dataset-access", () => ({
  useSharingPolicyQuery: () => ({ data: state.policy }),
}));
vi.mock("src/api/shared-links", () => ({
  useGetSharedLinks: (type, id) => {
    state.linksArgs.push([type, id]);
    return { data: type ? state.links : undefined };
  },
  useCreateSharedLink: () => ({ mutate: state.create, isPending: false }),
  useDeleteSharedLink: () => ({ mutate: state.revoke, isPending: false }),
  useReissueSharedLink: () => ({ mutate: state.reissue, isPending: false }),
}));
vi.mock("src/sections/common/ux/CopyButton", () => ({
  default: () => <button type="button">Copy</button>,
}));

const { default: PublicLinkSection } = await import("../PublicLinkSection");

const policy = (over = {}) => ({
  workspace_id: "ws1",
  workspace_name: "Support Agents",
  public_links: true,
  max_days: 30,
  expiry_choices: [1, 7, 30],
  default_expiry_days: 7,
  can_edit: true,
  ...over,
});
// SharedLinkListSerializer with dataset_public_link.describe.
const active = {
  id: "shl_a",
  resource_type: "dataset",
  resource_id: "ds",
  token: "tok123",
  access_type: "public",
  is_active: true,
  url_path: "/shared/tok123",
  expires_at: new Date(Date.now() + 5 * 86400_000).toISOString(),
  expires_in_days: 7,
  include: { rows: true, experiments: false, feedback: false },
  version: "latest",
  column_names: ["question", "answer"],
  views: 2,
  last_opened_at: new Date(Date.now() - 60_000).toISOString(),
  revoked_at: null,
  state: "active",
  opens: true,
};

// get-dataset-table's column_config.
const column = (id, name, over = {}) => ({
  id,
  name,
  origin_type: "OTHERS",
  data_type: "text",
  is_visible: true,
  is_frozen: null,
  role: null,
  ...over,
});
const TABLE = {
  column_config: [
    column("c1", "question"),
    column("c2", "internal note"),
    column("c3", "hidden for all", { is_visible: false }),
    column("c4", "Reviewer label", { origin_type: "annotation_label" }),
    column("c5", "Correct reason", { origin_type: "evaluation_reason" }),
  ],
  table: [],
  metadata: { total_rows: 0 },
};
let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  http.get.mockReset();
  http.get.mockImplementation(async (url) => ({
    data: {
      status: true,
      result: url.includes("/get-dataset-table/")
        ? TABLE
        : { splits: [], no_split_count: 0 },
    },
  }));
});

afterEach(() => {
  cleanup();
  state.revoke.mockReset();
  state.create.mockReset();
  state.reissue.mockReset();
  state.linksArgs = [];
  state.links = [];
});

describe("PublicLinkSection", () => {
  it("policy off, admin: the pointer, and the active link stays with Turn off and says it doesn't open", () => {
    state.policy = policy({ public_links: false });
    state.links = [{ ...active, opens: false }];
    render(<PublicLinkSection datasetId="ds" />);
    // Links are read while the policy is off too.
    expect(state.linksArgs.at(-1)).toEqual(["dataset", "ds"]);
    expect(screen.getByTestId("public-link-policy-off").textContent).toBe(
      "Public links are off for Support Agents. Turn them on in Workspace settings › General",
    );
    expect(screen.getByRole("textbox", { name: "Public link" }).value).toMatch(
      /\/shared\/tok123$/,
    );
    expect(screen.getByTestId("public-link-line").textContent).toMatch(
      /^This link doesn't open while public links are off for Support Agents\. Turning them on reopens it\. Expires /,
    );
    expect(
      screen.queryByRole("button", { name: "Create public link" }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Turn off" }));
    expect(state.revoke).toHaveBeenCalledWith("shl_a", expect.any(Object));
  });

  it("policy off, admin, no active link: only the pointer and earlier links, no Create", () => {
    state.policy = policy({ public_links: false });
    state.links = [
      {
        ...active,
        id: "shl_old",
        revoked_at: new Date().toISOString(),
        views: 0,
      },
    ];
    render(<PublicLinkSection datasetId="ds" />);
    expect(screen.getByTestId("public-link-policy-off")).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Create public link" }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "Turn off" })).toBeNull();
    expect(
      screen.getByRole("button", { name: "Earlier links (1)" }),
    ).toBeTruthy();
    expect(screen.getByText(/· not opened$/)).toBeTruthy();
  });

  it("policy off, non-admin: nothing at all; on: one line, no links read", () => {
    state.policy = policy({ public_links: false, can_edit: false });
    const { container } = render(<PublicLinkSection datasetId="ds" />);
    expect(container.textContent).toBe("");
    cleanup();
    state.policy = policy({ can_edit: false });
    render(<PublicLinkSection datasetId="ds" />);
    expect(screen.getByTestId("public-link-section").textContent).toContain(
      "Public links are on for this workspace; an admin creates them.",
    );
    expect(state.linksArgs.every(([type]) => type === null)).toBe(true);
  });

  it("the expiry choices and the default are the server's", async () => {
    state.policy = policy({
      max_days: 5,
      expiry_choices: [1, 5],
      default_expiry_days: 5,
    });
    render(<PublicLinkSection datasetId="ds" />, { wrapper });
    fireEvent.click(screen.getByRole("button", { name: "Create public link" }));
    const select = screen.getByLabelText("Link expires in");
    expect(select.textContent).toBe("5 days");
    fireEvent.mouseDown(select);
    const options = within(screen.getByRole("listbox"))
      .getAllByRole("option")
      .map((o) => o.textContent);
    expect(options).toEqual(["1 day", "5 days"]);
    fireEvent.click(screen.getByRole("option", { name: "1 day" }));
    const form = within(screen.getByTestId("public-link-form"));
    await form.findByRole("checkbox", { name: "question" });
    fireEvent.click(form.getByRole("button", { name: "Create" }));
    expect(state.create.mock.calls[0][0]).toEqual({
      resource_type: "dataset",
      resource_id: "ds",
      access_type: "public",
      expires_in_days: 1,
      column_ids: ["c1", "c2"],
      version: "latest",
    });
  });

  it("publishes the columns this person sees, never one hidden in their view", async () => {
    state.policy = policy();
    await client.fetchQuery(getDatasetQueryOptions("ds", 0, [], [], ""));
    const { result } = renderHook(
      () => useDataGridLayout("ds", { commands: false }),
      { wrapper },
    );
    act(() => result.current.hide("c2"));
    render(<PublicLinkSection datasetId="ds" />, { wrapper });
    fireEvent.click(screen.getByRole("button", { name: "Create public link" }));
    const form = within(screen.getByTestId("public-link-form"));
    expect(form.getByTestId("public-link-shows").textContent).toMatch(
      /Archived rows, experiments and human labels are left out.* A failed cell shows as empty, without its error\.$/,
    );
    await form.findByRole("checkbox", { name: "question" });
    // Not offered: hidden for everyone, a person's label, an eval's reason.
    expect(
      form
        .getAllByRole("checkbox")
        .map((box) => [box.closest("label").textContent, box.checked]),
    ).toEqual([
      ["question", true],
      ["internal note", false],
    ]);
    const create = form.getByRole("button", { name: "Create" });
    fireEvent.click(form.getByRole("checkbox", { name: "question" }));
    expect(create).toBeDisabled();
    fireEvent.click(form.getByRole("checkbox", { name: "question" }));
    fireEvent.click(create);
    expect(state.create.mock.calls[0][0].column_ids).toEqual(["c1"]);
    act(() => result.current.reset());
  });

  it("creates nothing while the columns can't be read", async () => {
    http.get.mockRejectedValue({ statusCode: 500 });
    state.policy = policy();
    render(<PublicLinkSection datasetId="ds" />, { wrapper });
    fireEvent.click(screen.getByRole("button", { name: "Create public link" }));
    expect(await screen.findByText(/columns couldn't be loaded/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Create" })).toBeDisabled();
  });

  it("policy on, admin, active link: the anyone line and Turn off", () => {
    state.policy = policy();
    state.links = [active];
    render(<PublicLinkSection datasetId="ds" />);
    expect(screen.queryByTestId("public-link-policy-off")).toBeNull();
    expect(screen.getByTestId("public-link-line").textContent).toMatch(
      /^Anyone with the link can see the rows of the latest version, without signing in\. Expires /,
    );
    expect(screen.getByTestId("public-link-columns").textContent).toBe(
      "Columns: question, answer",
    );
    expect(screen.getByRole("button", { name: "Turn off" })).toBeTruthy();
  });

  it("keeps the public link out of session replay", () => {
    state.policy = policy();
    state.links = [active];
    render(<PublicLinkSection datasetId="ds" />);
    const link = screen.getByRole("textbox", { name: "Public link" });
    expect(link.value).toMatch(/\/shared\//);
    expect(link.closest("[data-sentry-block].ph-no-capture")).not.toBeNull();
    // Only the link's own field: the line below it is recorded as before.
    expect(
      screen
        .getByTestId("public-link-line")
        .closest("[data-sentry-block], .ph-no-capture"),
    ).toBeNull();
  });

  it("lists legacy pre-versioning public links with a 1-click Reissue button and never crashes", () => {
    state.policy = policy();
    state.links = [
      {
        id: "shl_legacy_1",
        legacy: true,
        reissuable: true,
        opens: false,
        include: null,
        url_path: "",
        expires_at: new Date(Date.now() + 5 * 86400_000).toISOString(),
        revoked_at: null,
        views: 0,
      },
    ];
    render(<PublicLinkSection datasetId="ds" />);
    expect(screen.queryByRole("textbox", { name: "Public link" })).toBeNull();
    expect(screen.getByTestId("legacy-link-row-shl_legacy_1")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Reissue" }));
    expect(state.reissue).toHaveBeenCalledWith(
      "shl_legacy_1",
      expect.any(Object),
    );
  });
});
