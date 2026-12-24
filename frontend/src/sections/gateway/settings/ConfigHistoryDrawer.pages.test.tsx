import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import ConfigHistoryDrawer from "./ConfigHistoryDrawer";

// The drawer over the real hooks: only the HTTP client is replaced. The server
// below pages as the org config list does, and `active` is the version in use.
type Version = { id: string; version: number; is_active: boolean };
type PageParams = { limit?: number; before_version?: number };

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("src/utils/axios", async (original) => {
  const actual = await original<typeof import("src/utils/axios")>();
  return { ...actual, default: { ...actual.default, get, post } };
});
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const LIST = "/agentcc/org-configs/";
const LOAD_OLDER = "Load older versions";
const EMPTY = { added: {}, removed: {}, changed: {} };

let newest: number;
let active: number;
let failOlder: boolean;
let failList: boolean;

const row = (version: number): Version => ({
  id: `cfg-${version}`,
  version,
  is_active: version === active,
});

function listPage({ limit, before_version }: PageParams = {}) {
  const top = Math.min(newest, (before_version ?? Infinity) - 1);
  const all = Array.from({ length: Math.max(top, 0) }, (_, i) => row(top - i));
  const result = all.slice(0, limit);
  return {
    status: true,
    result,
    ...(result.length < all.length && {
      next_before_version: result[result.length - 1].version,
    }),
  };
}

const listCalls = () =>
  get.mock.calls.filter(([url]) => url === LIST).map(([, config]) => config);
const shownVersions = () =>
  screen.queryAllByText(/^v\d+$/).map((el) => Number(el.textContent?.slice(1)));
const range = (from: number, to: number) =>
  Array.from({ length: from - to + 1 }, (_, i) => from - i);
const itemOf = (version: number) =>
  within(screen.getByText(`v${version}`).closest("li") as HTMLElement);

function renderDrawer(activeConfig = row(active)) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ConfigHistoryDrawer
        open
        onClose={vi.fn()}
        onActivated={vi.fn()}
        activeConfig={activeConfig}
      />
    </QueryClientProvider>,
  );
  return client;
}

beforeEach(() => {
  newest = 45;
  active = 45;
  failOlder = false;
  failList = false;
  post.mockReset();
  get.mockReset().mockImplementation(async (url, config) => {
    if (url !== LIST)
      return { data: { result: { routing: EMPTY, warnings: [] } } };
    if (failList || (failOlder && config?.params?.before_version))
      throw { statusCode: 500, message: "down" };
    return { data: listPage(config?.params) };
  });
});

describe("config history in pages", () => {
  it("loads the newest 20 versions first", async () => {
    renderDrawer();
    expect(
      await screen.findByRole("button", { name: LOAD_OLDER }),
    ).toBeEnabled();
    expect(shownVersions()).toEqual(range(45, 26));
    expect(listCalls()).toHaveLength(1);
    expect(listCalls()[0].params.limit).toBe(20);
  });

  it("adds the older versions page by page until the oldest one", async () => {
    const user = userEvent.setup();
    renderDrawer();
    await user.click(await screen.findByRole("button", { name: LOAD_OLDER }));
    await waitFor(() => expect(shownVersions()).toEqual(range(45, 6)));
    expect(screen.queryByText("No older versions")).toBeNull();

    // A version saved meanwhile moves no page.
    newest = 46;
    await user.click(screen.getByRole("button", { name: LOAD_OLDER }));
    await waitFor(() => expect(shownVersions()).toEqual(range(45, 1)));
    expect(screen.queryByRole("button", { name: LOAD_OLDER })).toBeNull();
    expect(screen.getByText("No older versions")).toBeInTheDocument();
    expect(listCalls().map(({ params }) => params.before_version)).toEqual([
      undefined,
      26,
      6,
    ]);
  });

  it("keeps the loaded versions when the next page fails, and tries again", async () => {
    const user = userEvent.setup();
    renderDrawer();
    failOlder = true;
    await user.click(await screen.findByRole("button", { name: LOAD_OLDER }));
    expect(
      await screen.findByText("Could not load older versions."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Could not load history/)).toBeNull();
    expect(shownVersions()).toEqual(range(45, 26));

    failOlder = false;
    await user.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(shownVersions()).toEqual(range(45, 6)));
    expect(screen.queryByText("Could not load older versions.")).toBeNull();
  });

  it("reads every loaded page again after a save, with no gap or repeat", async () => {
    const user = userEvent.setup();
    const client = renderDrawer();
    await user.click(await screen.findByRole("button", { name: LOAD_OLDER }));
    await waitFor(() => expect(shownVersions()).toEqual(range(45, 6)));

    newest = 46;
    active = 46;
    client.invalidateQueries({ queryKey: ["agentcc-org-config-history"] });
    await waitFor(() => expect(shownVersions()).toEqual(range(46, 7)));
    expect(itemOf(46).getByText("Active")).toBeInTheDocument();
    expect(screen.getAllByText("Active")).toHaveLength(1);
  });

  it("says nothing of older versions when there are none at all", async () => {
    newest = 0;
    renderDrawer();
    expect(await screen.findByText("No config history yet")).toBeVisible();
    expect(listCalls()[0].params.limit).toBe(20);
    expect(screen.queryByRole("button", { name: LOAD_OLDER })).toBeNull();
    expect(screen.queryByText("No older versions")).toBeNull();
  });
});

describe("the active version", () => {
  it("is the one the list marks when the settings page read it earlier", async () => {
    newest = 46;
    active = 46;
    renderDrawer({ ...row(45), is_active: true });
    await screen.findByText("v46");
    expect(itemOf(46).getByText("Active")).toBeInTheDocument();
    expect(itemOf(45).queryByText("Active")).toBeNull();
    expect(itemOf(45).getByRole("button", { name: "Activate" })).toBeEnabled();
  });

  it("is the one just activated while the list cannot be read again", async () => {
    const user = userEvent.setup();
    renderDrawer();
    await screen.findByText("v44");
    await user.click(itemOf(44).getByRole("button", { name: "Activate" }));
    post.mockResolvedValue({
      data: { result: { ...row(44), is_active: true } },
    });
    failList = true;
    await user.click(
      await screen.findByRole("button", { name: "Activate v44" }),
    );
    expect(await screen.findByText(/Could not load history/)).toBeVisible();
    expect(itemOf(44).getByText("Active")).toBeInTheDocument();
    expect(itemOf(45).queryByText("Active")).toBeNull();
  });
});

describe("an active version older than the loaded ones", () => {
  beforeEach(() => {
    active = 3;
  });

  it("is named, and marked in the list once it is loaded", async () => {
    const user = userEvent.setup();
    renderDrawer();
    const note = /^v3 is active\. It is older than the versions shown here\.$/;
    expect(await screen.findByText(note)).toBeInTheDocument();
    expect(screen.queryByText("Active")).toBeNull();

    await user.click(await screen.findByRole("button", { name: LOAD_OLDER }));
    await waitFor(() => expect(shownVersions()).toContain(6));
    await user.click(screen.getByRole("button", { name: LOAD_OLDER }));
    await waitFor(() => expect(shownVersions()).toContain(3));
    expect(itemOf(3).getByText("Active")).toBeInTheDocument();
    expect(itemOf(3).queryByRole("button", { name: "Activate" })).toBeNull();
    expect(screen.queryByText(note)).toBeNull();
  });

  it("is what Activate compares with", async () => {
    const user = userEvent.setup();
    renderDrawer();
    await screen.findByText("v44");
    await user.click(itemOf(44).getByRole("button", { name: "Activate" }));
    expect(
      await screen.findByText("Activate v44 (replaces v3)"),
    ).toBeInTheDocument();
    expect(get).toHaveBeenCalledWith("/agentcc/org-configs/cfg-44/diff/", {
      params: { compare_to: "cfg-3" },
    });
  });

  it("opens View for a version loaded later", async () => {
    const user = userEvent.setup();
    renderDrawer();
    await user.click(await screen.findByRole("button", { name: LOAD_OLDER }));
    await screen.findByText("v10");
    await user.click(itemOf(10).getByRole("button", { name: "View" }));
    expect(
      await screen.findByRole("dialog", { name: "Config v10" }),
    ).toBeInTheDocument();
  });
});
