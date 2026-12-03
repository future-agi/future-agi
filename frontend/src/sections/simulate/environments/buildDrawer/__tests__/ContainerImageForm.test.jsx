import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  render as baseRender,
  fireEvent,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => vi.fn() };
});

vi.mock("notistack", async () => {
  const actual = await vi.importActual("notistack");
  return { ...actual, enqueueSnackbar: vi.fn() };
});

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: { items: [], total: 0 },
    isLoading: false,
  }),
}));

vi.mock("src/api/harness/releases", () => ({
  HARNESS_RELEASES_KEY: ["harness-releases"],
  useHarnessReleases: () => ({ data: [], isLoading: false }),
  createHarnessAdaptation: vi.fn(),
  useHarnessReleaseFit: () => ({}),
}));

vi.mock("src/api/simulate-environments/containerImageWorlds", async (orig) => {
  const actual = await orig();
  return {
    ...actual,
    inspectImageWorld: vi.fn(),
    getImageWorld: vi.fn(),
    reviewImageWorld: vi.fn(),
    proveImageWorld: vi.fn(),
    publishImageWorld: vi.fn(),
  };
});

const { HARNESS_RELEASES_KEY } = await import("src/api/harness/releases");
const {
  ACTIVE_IMAGE_WORLD_STORAGE_KEY,
  inspectImageWorld,
  getImageWorld,
  reviewImageWorld,
  proveImageWorld,
  publishImageWorld,
} = await import("src/api/simulate-environments/containerImageWorlds");
const { enqueueSnackbar } = await import("notistack");
const { default: BuildEnvironmentDrawer } = await import(
  "../BuildEnvironmentDrawer"
);

const PINNED_IMAGE = `ghcr.io/acme/returns-desk@sha256:${"0123456789abcdef".repeat(4)}`;
const RELEASE_DIGEST = `sha256:${"a".repeat(64)}`;

const NOT_RUN_CHECKS = {
  starts_from_pinned_image: "not_run",
  resets_to_same_state_twice: "not_run",
  reference_solution_passes: "not_run",
  wrong_answer_fails: "not_run",
};

const ALL_PASSED_CHECKS = {
  starts_from_pinned_image: "passed",
  resets_to_same_state_twice: "passed",
  reference_solution_passes: "passed",
  wrong_answer_fails: "passed",
};

const SAMPLE_WORLD = {
  id: "img-world-1",
  name: "returns_desk",
  image_ref: PINNED_IMAGE,
  runtime: "sqlite_mcp",
  status: "inspected",
  error: null,
  tables: [
    {
      name: "customers",
      row_count: 42,
      columns: [
        { name: "id", type: "uuid" },
        { name: "email", type: "text" },
        { name: "phone", type: "text" },
      ],
    },
    {
      name: "orders",
      row_count: 120,
      columns: [
        { name: "id", type: "uuid" },
        { name: "customer_id", type: "uuid" },
        { name: "total_cents", type: "integer" },
        { name: "status", type: "text" },
      ],
    },
  ],
  tools: [
    {
      name: "get_order",
      label: "Get order",
      description: "Looks up an order by order_id.",
    },
    {
      name: "issue_refund",
      label: "Issue refund",
      description: "Refunds an eligible order and updates status.",
    },
  ],
  personal_data: [
    {
      table: "customers",
      column: "email",
      kind: "email",
      action: "replace_with_generated_data",
    },
    {
      table: "customers",
      column: "phone",
      kind: "phone_number",
      action: "replace_with_generated_data",
    },
  ],
  relationships: [
    {
      from_table: "orders",
      from_column: "customer_id",
      to_table: "customers",
      to_column: "id",
    },
  ],
  reviews: {
    tables: false,
    tools: false,
    personal_data: false,
    relationships: false,
  },
  checks: NOT_RUN_CHECKS,
  check_details: {},
  release_digest: null,
  suite_digest: null,
};

function renderDrawer() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
  const onClose = vi.fn();
  const view = baseRender(
    <QueryClientProvider client={queryClient}>
      <BuildEnvironmentDrawer open onClose={onClose} />
    </QueryClientProvider>,
  );
  return { queryClient, invalidateSpy, onClose, unmount: view.unmount };
}

function openContainerImageForm() {
  const row = screen.getByRole("listitem", {
    name: "From your container image",
  });
  expect(within(row).queryByText("UI only")).toBeNull();
  fireEvent.click(
    within(row).getByRole("button", { name: "Inspect an image" }),
  );
}

beforeEach(() => {
  window.__FUTURE_AGI_CONFIG__ = {
    VITE_CONTAINER_IMAGE_WORLDS_ENABLED: "true",
  };
  sessionStorage.clear();
  inspectImageWorld.mockReset();
  getImageWorld.mockReset();
  reviewImageWorld.mockReset();
  proveImageWorld.mockReset();
  publishImageWorld.mockReset();
  enqueueSnackbar.mockClear();
});

afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
});

describe("ContainerImageForm (World from your image)", () => {
  it("validates digest-pinned @sha256: image refs and snake_case world name slugs", () => {
    renderDrawer();
    openContainerImageForm();

    const header = screen.getByRole("button", {
      name: /^Back to /,
    }).parentElement;
    expect(
      within(header).getByText("World from your image"),
    ).toBeInTheDocument();
    expect(within(header).queryByText("UI only")).toBeNull();
    expect(
      screen.getByText(
        "Inspected in an isolated sandbox: no network, no secrets, a read-only copy.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Runtime" })).toHaveTextContent(
      "SQLite database + MCP server",
    );

    const inspectBtn = screen.getByRole("button", { name: "Inspect image" });
    expect(inspectBtn).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Publish private release" }),
    ).toBeDisabled();

    const imageInput = screen.getByRole("textbox", { name: "Image" });
    fireEvent.change(imageInput, {
      target: { value: "ghcr.io/acme/returns-desk:latest" },
    });
    expect(screen.getByRole("alert")).toHaveTextContent(/@sha256:/);
    expect(inspectBtn).toBeDisabled();

    fireEvent.change(imageInput, { target: { value: PINNED_IMAGE } });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(inspectBtn).toBeEnabled();

    // Invalid hyphenated slug name blocks submit
    const nameInput = screen.getByRole("textbox", {
      name: "World name (optional)",
    });
    fireEvent.change(nameInput, { target: { value: "returns-desk" } });
    expect(screen.getByRole("alert")).toHaveTextContent(
      /lowercase letters, numbers, and underscores/i,
    );
    expect(inspectBtn).toBeDisabled();

    fireEvent.change(nameInput, { target: { value: "returns_desk" } });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(inspectBtn).toBeEnabled();
  });

  it("runs the full 6-step inspect -> 4x review -> prove -> publish flow with strict gating and honest workspace copy", async () => {
    let resolveInspect;
    inspectImageWorld.mockReturnValue(
      new Promise((resolve) => {
        resolveInspect = resolve;
      }),
    );

    const reviewState = { ...SAMPLE_WORLD.reviews };
    reviewImageWorld.mockImplementation(async (_id, { section, approved }) => {
      reviewState[section] = approved;
      return { ...SAMPLE_WORLD, reviews: { ...reviewState } };
    });

    proveImageWorld.mockResolvedValue({
      ...SAMPLE_WORLD,
      status: "proved",
      reviews: {
        tables: true,
        tools: true,
        personal_data: true,
        relationships: true,
      },
      checks: ALL_PASSED_CHECKS,
      check_details: {
        starts_from_pinned_image: { digest: PINNED_IMAGE },
      },
    });

    publishImageWorld.mockResolvedValue({
      ...SAMPLE_WORLD,
      status: "published",
      reviews: {
        tables: true,
        tools: true,
        personal_data: true,
        relationships: true,
      },
      checks: ALL_PASSED_CHECKS,
      release_digest: RELEASE_DIGEST,
    });

    const { invalidateSpy } = renderDrawer();
    openContainerImageForm();

    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
    });
    fireEvent.change(
      screen.getByRole("textbox", { name: "World name (optional)" }),
      { target: { value: "returns_desk" } },
    );

    // Step 1: Inspect (disables inputs while inspecting)
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));
    expect(
      screen.getByText(
        "Starting the image in isolation and reading its schema and API…",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Image" })).toBeDisabled();
    expect(
      screen.getByRole("textbox", { name: "World name (optional)" }),
    ).toBeDisabled();
    expect(inspectImageWorld).toHaveBeenCalledWith({
      image_ref: PINNED_IMAGE,
      runtime: "sqlite_mcp",
      name: "returns_desk",
    });

    resolveInspect(SAMPLE_WORLD);

    // Steps 2-6 appear with real backend field shapes + human-readable actions
    expect(await screen.findByText("2. Tables (2)")).toBeInTheDocument();
    expect(sessionStorage.getItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY)).toBe(
      "img-world-1",
    );
    expect(screen.getByRole("button", { name: "Inspect again" })).toBeEnabled();
    expect(screen.getByText("customers")).toBeInTheDocument();
    expect(
      screen.getByText("3 columns · 42 rows in the image"),
    ).toBeInTheDocument();
    expect(screen.getByText("3. Tools (2)")).toBeInTheDocument();
    expect(screen.getByText("Issue refund")).toBeInTheDocument();
    expect(
      screen.getByText("4. Personal data (2 columns)"),
    ).toBeInTheDocument();
    expect(screen.getByText("customers.email")).toBeInTheDocument();
    expect(screen.getByText("email")).toBeInTheDocument();
    expect(screen.getByText("phone number")).toBeInTheDocument();
    expect(screen.getAllByText("Replace with generated data")).toHaveLength(2);
    expect(screen.getByText("5. Relationships (1)")).toBeInTheDocument();
    expect(
      screen.getByText("orders.customer_id → customers.id"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("6. Prove it resets and grades"),
    ).toBeInTheDocument();
    expect(screen.getAllByText("Not run")).toHaveLength(4);

    // Gating at 0/4..3/4 reviewed
    const runChecksBtn = screen.getByRole("button", { name: "Run checks" });
    const publishBtn = screen.getByRole("button", {
      name: "Publish private release",
    });
    expect(runChecksBtn).toBeDisabled();
    expect(publishBtn).toBeDisabled();

    const tick = async (label, section) => {
      fireEvent.click(
        screen.getByRole("checkbox", { name: `${label}: Looks right` }),
      );
      await waitFor(() =>
        expect(reviewImageWorld).toHaveBeenCalledWith("img-world-1", {
          section,
          approved: true,
        }),
      );
    };

    await tick("Tables", "tables");
    await tick("Tools", "tools");
    await tick("Personal data", "personal_data");

    // Still blocked at 3/4
    expect(runChecksBtn).toBeDisabled();
    expect(publishBtn).toBeDisabled();
    expect(
      screen.getByText(
        "Tick Looks right on Tables, Tools, Personal data and Relationships first (3 of 4 reviewed).",
      ),
    ).toBeInTheDocument();

    // 4th tick unlocks Run checks, NOT Publish yet
    await tick("Relationships", "relationships");
    await waitFor(() => expect(runChecksBtn).toBeEnabled());
    expect(publishBtn).toBeDisabled();

    // Step 6: Run checks
    fireEvent.click(runChecksBtn);
    await waitFor(() =>
      expect(proveImageWorld).toHaveBeenCalledWith("img-world-1"),
    );
    expect(await screen.findAllByText("Passed")).toHaveLength(4);
    expect(publishBtn).toBeEnabled();

    // Publish private release -> honest workspace copy + clears active storage
    fireEvent.click(publishBtn);
    await waitFor(() =>
      expect(publishImageWorld).toHaveBeenCalledWith("img-world-1", {
        name: "returns_desk",
      }),
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Published as a private environment release in your organization.",
      { variant: "success" },
    );
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: HARNESS_RELEASES_KEY,
    });
    expect(sessionStorage.getItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY)).toBeNull();
    expect(
      screen.getByText(/private environment release is registered/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Add a scenario suite next to run it/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Published" })).toBeDisabled();
  });

  it("keeps Publish private release disabled if any proof check fails", async () => {
    const allReviewed = {
      ...SAMPLE_WORLD,
      reviews: {
        tables: true,
        tools: true,
        personal_data: true,
        relationships: true,
      },
    };
    inspectImageWorld.mockResolvedValue(allReviewed);
    proveImageWorld.mockResolvedValue({
      ...allReviewed,
      checks: {
        starts_from_pinned_image: "passed",
        resets_to_same_state_twice: "failed",
        reference_solution_passes: "passed",
        wrong_answer_fails: "passed",
      },
      check_details: {
        resets_to_same_state_twice: "Row count drifted after reset.",
      },
    });

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));

    const runChecksBtn = await screen.findByRole("button", {
      name: "Run checks",
    });
    fireEvent.click(runChecksBtn);

    expect(
      await screen.findByText("Row count drifted after reset."),
    ).toBeInTheDocument();
    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(screen.getAllByText("Passed")).toHaveLength(3);
    expect(
      screen.getByRole("button", { name: "Publish private release" }),
    ).toBeDisabled();
    expect(publishImageWorld).not.toHaveBeenCalled();
  });

  it("shows server refusal errors cleanly for inspect, review, and publish failures", async () => {
    // 1. Inspect error
    inspectImageWorld.mockRejectedValueOnce({
      response: {
        data: { detail: "Image runtime is unsupported: no SQLite MCP found." },
      },
    });

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));
    expect(
      await screen.findByText(
        "Image runtime is unsupported: no SQLite MCP found.",
      ),
    ).toBeInTheDocument();

    // 2. Review error
    inspectImageWorld.mockResolvedValueOnce(SAMPLE_WORLD);
    reviewImageWorld.mockRejectedValueOnce({
      response: { data: { detail: "Inspection is locked for review." } },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));
    await screen.findByText("2. Tables (2)");

    const tablesCheckbox = screen.getByRole("checkbox", {
      name: "Tables: Looks right",
    });
    fireEvent.click(tablesCheckbox);
    expect(
      await screen.findByText("Inspection is locked for review."),
    ).toBeInTheDocument();
    expect(tablesCheckbox).not.toBeChecked();

    // 3. Publish error
    const provedWorld = {
      ...SAMPLE_WORLD,
      status: "proved",
      reviews: {
        tables: true,
        tools: true,
        personal_data: true,
        relationships: true,
      },
      checks: ALL_PASSED_CHECKS,
    };
    reviewImageWorld.mockResolvedValueOnce(provedWorld);
    publishImageWorld.mockRejectedValueOnce({
      response: {
        data: { detail: "Release sealing failed: digest mismatch." },
      },
    });
    fireEvent.click(tablesCheckbox);
    const publishBtn = await screen.findByRole("button", {
      name: "Publish private release",
    });
    await waitFor(() => expect(publishBtn).toBeEnabled());
    fireEvent.click(publishBtn);
    expect(
      await screen.findByText("Release sealing failed: digest mismatch."),
    ).toBeInTheDocument();
    expect(publishBtn).toBeEnabled();
  });

  it("clears stale inspection results and active storage when editing imageRef or worldName", async () => {
    inspectImageWorld.mockResolvedValue(SAMPLE_WORLD);

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));
    await screen.findByText("2. Tables (2)");
    expect(sessionStorage.getItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY)).toBe(
      "img-world-1",
    );

    // Editing imageRef clears stale world
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: {
        value: `ghcr.io/acme/other-world@sha256:${"fedcba9876543210".repeat(4)}`,
      },
    });
    expect(screen.queryByText("2. Tables (2)")).toBeNull();
    expect(sessionStorage.getItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY)).toBeNull();

    // Re-inspect and edit worldName -> preserves the inspected world so user can rename before publish
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));
    await screen.findByText("2. Tables (2)");
    fireEvent.change(
      screen.getByRole("textbox", { name: "World name (optional)" }),
      { target: { value: "renamed_world" } },
    );
    expect(screen.getByText("2. Tables (2)")).toBeInTheDocument();
    expect(sessionStorage.getItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY)).toBe(
      "img-world-1",
    );
  });

  it("resets checks to Not run and disables Publish when unticking a review after prove", async () => {
    const provedWorld = {
      ...SAMPLE_WORLD,
      status: "proved",
      reviews: {
        tables: true,
        tools: true,
        personal_data: true,
        relationships: true,
      },
      checks: ALL_PASSED_CHECKS,
    };
    inspectImageWorld.mockResolvedValue(provedWorld);
    reviewImageWorld.mockResolvedValue({
      ...SAMPLE_WORLD,
      status: "inspected",
      reviews: {
        tables: false,
        tools: true,
        personal_data: true,
        relationships: true,
      },
      checks: NOT_RUN_CHECKS,
      check_details: {},
    });

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));

    const publishBtn = await screen.findByRole("button", {
      name: "Publish private release",
    });
    expect(publishBtn).toBeEnabled();
    expect(screen.getAllByText("Passed")).toHaveLength(4);

    fireEvent.click(
      screen.getByRole("checkbox", { name: "Tables: Looks right" }),
    );
    await waitFor(() =>
      expect(reviewImageWorld).toHaveBeenCalledWith("img-world-1", {
        section: "tables",
        approved: false,
      }),
    );
    expect(await screen.findAllByText("Not run")).toHaveLength(4);
    expect(publishBtn).toBeDisabled();
    expect(screen.getByRole("button", { name: "Run checks" })).toBeDisabled();
  });

  it("resumes an active world from sessionStorage via getImageWorld on reopen", async () => {
    sessionStorage.setItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY, "img-world-1");
    getImageWorld.mockResolvedValue({
      ...SAMPLE_WORLD,
      reviews: {
        tables: true,
        tools: true,
        personal_data: false,
        relationships: false,
      },
    });

    renderDrawer();
    openContainerImageForm();

    await waitFor(() =>
      expect(getImageWorld).toHaveBeenCalledWith("img-world-1"),
    );
    expect(await screen.findByText("2. Tables (2)")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Image" })).toHaveValue(
      PINNED_IMAGE,
    );
    expect(
      screen.getByRole("checkbox", { name: "Tables: Looks right" }),
    ).toBeChecked();
    expect(
      screen.getByRole("checkbox", { name: "Personal data: Looks right" }),
    ).not.toBeChecked();
  });
});
