import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  render as baseRender,
  fireEvent,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { topicWaits } from "../../workspace/__tests__/topicWaits";
import { readReturnToTopic } from "../../workspace/returnToTopic";

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => mocks.navigate };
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
    listImageWorlds: vi.fn(),
    reviewImageWorld: vi.fn(),
    buildImageWorld: vi.fn(),
  };
});

const { myEnvironmentsListKey } = await import(
  "src/api/simulate-environments/environments"
);
const {
  ACTIVE_IMAGE_WORLD_STORAGE_KEY,
  inspectImageWorld,
  getImageWorld,
  reviewImageWorld,
  buildImageWorld,
} = await import("src/api/simulate-environments/containerImageWorlds");
const { default: BuildEnvironmentDrawer } = await import(
  "../BuildEnvironmentDrawer"
);

const IMAGE_DIGEST = `sha256:${"0123456789abcdef".repeat(4)}`;
const PINNED_IMAGE = `ghcr.io/acme/returns-desk@${IMAGE_DIGEST}`;
const NEW_IMAGE = `ghcr.io/acme/returns-desk@sha256:${"fedcba9876543210".repeat(4)}`;
const RELEASE_DIGEST = `sha256:${"a".repeat(64)}`;

const NOT_RUN_CHECKS = {
  starts_from_pinned_image: "not_run",
  resets_to_same_state_twice: "not_run",
  reference_solution_passes: "not_run",
  wrong_answer_fails: "not_run",
};

const SAMPLE_WORLD = {
  id: "img-world-1",
  name: "returns_desk",
  image_ref: PINNED_IMAGE,
  resolved_image_digest: IMAGE_DIGEST,
  runtime: "postgres_rest",
  status: "inspected",
  error: null,
  inspected_at: "2026-12-03T10:15:00Z",
  tables: [
    {
      name: "customers",
      row_count: 4200,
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
      mutates_state: false,
    },
    {
      name: "issue_refund",
      label: "Issue refund",
      description: "",
      mutates_state: true,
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
  checks_passed: 0,
  checks_ran: false,
  release_digest: null,
  suite_digest: null,
};

function renderDrawer(props = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
  const onClose = vi.fn();
  const view = baseRender(
    <QueryClientProvider client={queryClient}>
      <BuildEnvironmentDrawer open onClose={onClose} {...props} />
    </QueryClientProvider>,
  );
  return { queryClient, invalidateSpy, onClose, unmount: view.unmount };
}

function openContainerImageForm() {
  const row = screen.getByRole("listitem", {
    name: "From your container image",
  });
  expect(within(row).queryByText("UI only")).toBeNull();
  expect(within(row).queryByText(/any container|all providers/i)).toBeNull();
  fireEvent.click(
    within(row).getByRole("button", { name: "Inspect an image" }),
  );
}

beforeEach(() => {
  window.__FUTURE_AGI_CONFIG__ = {
    VITE_CONTAINER_IMAGE_WORLDS_ENABLED: "true",
  };
  sessionStorage.clear();
  localStorage.clear();
  inspectImageWorld.mockReset();
  getImageWorld.mockReset();
  reviewImageWorld.mockReset();
  buildImageWorld.mockReset();
  mocks.navigate.mockReset();
});

afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
});

describe("ContainerImageForm (World from your image)", () => {
  it("lists all 3 supported runtimes and distinguishes tag-only refs from malformed refs and invalid slugs", () => {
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
        "Read-only metadata inspection: only table schemas and tool definitions are stored — no row values or secrets.",
      ),
    ).toBeInTheDocument();

    // Detect automatically + all 6 supported runtimes available in Runtime select
    const runtimeSelect = screen.getByRole("combobox", { name: "Runtime" });
    expect(runtimeSelect).toHaveTextContent("Detect automatically");
    fireEvent.mouseDown(runtimeSelect);
    const listbox = screen.getByRole("listbox");
    for (const label of [
      "Detect automatically",
      "Postgres database + REST API",
      "Postgres database + MCP server",
      "MySQL database + REST API",
      "MySQL database + MCP server",
      "SQLite database + REST API",
      "SQLite database + MCP server",
    ]) {
      expect(
        within(listbox).getByRole("option", { name: label }),
      ).toBeInTheDocument();
    }
    fireEvent.click(
      within(listbox).getByRole("option", {
        name: "SQLite database + MCP server",
      }),
    );
    expect(runtimeSelect).toHaveTextContent("SQLite database + MCP server");

    const inspectBtn = screen.getByRole("button", { name: "Inspect image" });
    expect(inspectBtn).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Build environment" }),
    ).toBeDisabled();

    // Tag-only ref gets Vel's specific message
    const imageInput = screen.getByRole("textbox", { name: "Image" });
    fireEvent.change(imageInput, {
      target: { value: "ghcr.io/acme/returns-desk:latest" },
    });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(
      screen.getByText("We'll pin this tag to its current digest."),
    ).toBeInTheDocument();
    expect(inspectBtn).toBeEnabled();

    // Uppercase sha256 hex digest gets specific lowercase guidance
    fireEvent.change(imageInput, {
      target: {
        value: `ghcr.io/acme/returns-desk@sha256:${"0123456789ABCDEF".repeat(4)}`,
      },
    });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Digest must use lowercase hex characters (sha256:…)",
    );
    expect(inspectBtn).toBeDisabled();

    // Malformed ref gets malformed guidance
    fireEvent.change(imageInput, {
      target: { value: "ghcr.io/acme/returns-desk" },
    });
    expect(screen.getByRole("alert")).toHaveTextContent(
      /Enter a digest-pinned image reference/i,
    );
    expect(inspectBtn).toBeDisabled();

    // Valid digest-pinned ref clears error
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

  it("runs all 9 screens: inspect stages -> review + PII action selector + what we didn't read -> prove -> publish -> re-inspect", async () => {
    let resolveInspect;
    inspectImageWorld.mockReturnValue(
      new Promise((resolve) => {
        resolveInspect = resolve;
      }),
    );

    let reviewState = { ...SAMPLE_WORLD.reviews };
    let piiActionsState = {
      "customers.email": "replace_with_generated_data",
      "customers.phone": "replace_with_generated_data",
    };
    reviewImageWorld.mockImplementation(
      async (_id, { section, approved, personal_data_actions }) => {
        reviewState = { ...reviewState, [section]: approved };
        if (personal_data_actions) {
          piiActionsState = { ...piiActionsState, ...personal_data_actions };
        }
        return {
          ...SAMPLE_WORLD,
          reviews: { ...reviewState },
          personal_data: SAMPLE_WORLD.personal_data.map((c) => ({
            ...c,
            action: piiActionsState[`${c.table}.${c.column}`] || c.action,
          })),
        };
      },
    );

    buildImageWorld.mockResolvedValue({
      job: { job_id: "job-1" },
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

    // Step 1: Inspect -> staged inspection progress appears while inspecting
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));
    expect(
      await screen.findByText(
        "Reading the image's files (the image is never started)…",
      ),
    ).toBeInTheDocument();
    const progressList = screen.getByRole("list", {
      name: "Inspection progress",
    });
    expect(progressList).toHaveAttribute("aria-live", "polite");
    expect(
      within(progressList).getByText("Resolve pinned digest"),
    ).toBeInTheDocument();
    expect(
      within(progressList).getByText("Verify registry access"),
    ).toBeInTheDocument();
    expect(
      within(progressList).getByText("Detect supported runtime"),
    ).toBeInTheDocument();
    expect(
      within(progressList).getByText("Read schema, tools & personal data"),
    ).toBeInTheDocument();

    expect(inspectImageWorld).toHaveBeenCalledWith({
      image_ref: PINNED_IMAGE,
      runtime: "auto",
      name: "returns_desk",
    });

    resolveInspect(SAMPLE_WORLD);

    // Screen 3 & 4: Tables counted (not read), Tools, PII selector, Relationships, What we didn't read
    expect(await screen.findByText("2. Tables (2)")).toBeInTheDocument();
    expect(sessionStorage.getItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY)).toBe(
      "img-world-1",
    );
    expect(screen.getByRole("button", { name: "Inspect again" })).toBeEnabled();
    expect(screen.getByText("customers")).toBeInTheDocument();
    expect(
      screen.getByText("3 columns · 4,200 rows counted (not read)"),
    ).toBeInTheDocument();
    expect(screen.getByText("3. Tools (2)")).toBeInTheDocument();
    expect(screen.getByText("issue_refund")).toBeInTheDocument();
    expect(screen.getByText("Reads")).toBeInTheDocument();
    expect(screen.getByText("Writes")).toBeInTheDocument();
    expect(screen.getByText("Writes to the world")).toBeInTheDocument();
    expect(
      screen.getByText("4. Personal data (2 columns)"),
    ).toBeInTheDocument();
    expect(screen.getByText("customers.email")).toBeInTheDocument();
    expect(screen.getByText("email")).toBeInTheDocument();
    expect(screen.getByText("phone number")).toBeInTheDocument();

    // Per-column PII action dropdown calls reviewImageWorld with personal_data_actions
    const emailActionInput = screen.getByLabelText(
      "Action for customers.email",
    );
    fireEvent.mouseDown(emailActionInput.previousSibling || emailActionInput);
    const piiMenu = screen.getByRole("listbox");
    fireEvent.click(
      within(piiMenu).getByRole("option", { name: "Leave the column out" }),
    );
    await waitFor(() =>
      expect(reviewImageWorld).toHaveBeenCalledWith("img-world-1", {
        section: "personal_data",
        approved: false,
        personal_data_actions: {
          "customers.email": "drop_column",
          "customers.phone": "replace_with_generated_data",
        },
      }),
    );

    // Relationships + "What we didn't read"
    expect(screen.getByText("5. Relationships (1)")).toBeInTheDocument();
    expect(
      screen.getByText("orders.customer_id → customers.id"),
    ).toBeInTheDocument();
    expect(screen.getByText("What we didn't read")).toBeInTheDocument();
    expect(screen.getByText("Table row values")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Rows are counted for scale, never read, sampled, or stored.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Live external services & network traffic"),
    ).toBeInTheDocument();

    // Build environment footer stays disabled until all 4 reviews are ticked
    const buildBtn = screen.getByRole("button", { name: "Build environment" });
    expect(buildBtn).toBeDisabled();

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
    expect(
      screen.getByText(
        "Next: tick Looks right on Tools, Personal data and Relationships first (1 of 4 reviewed).",
      ),
    ).toBeInTheDocument();

    await tick("Tools", "tools");
    await tick("Personal data", "personal_data");

    // Still blocked at 3/4, naming only Relationships!
    expect(buildBtn).toBeDisabled();
    expect(
      screen.getByText(
        "Next: tick Looks right on Relationships first (3 of 4 reviewed).",
      ),
    ).toBeInTheDocument();

    // 4th tick unlocks Build environment
    await tick("Relationships", "relationships");
    await waitFor(() => expect(buildBtn).toBeEnabled());
    expect(
      screen.getByText(
        "Building proves it resets and grades (4 checks) and writes starter scenarios.",
      ),
    ).toBeInTheDocument();

    // Click Build environment -> starts hosted design job, keeps active id until published, navigates to workspace
    topicWaits();
    fireEvent.click(buildBtn);
    await waitFor(() =>
      expect(buildImageWorld).toHaveBeenCalledWith("img-world-1", {
        name: "returns_desk",
      }),
    );
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: myEnvironmentsListKey(),
    });
    expect(sessionStorage.getItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY)).toBe(
      "img-world-1",
    );
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/job-1",
    );
    expect(readReturnToTopic()?.environmentId).toBe("job-1");
  });

  it("keeps Build clickable if an inspection is building without a bound design_job_id", async () => {
    sessionStorage.setItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY, "img-world-1");
    getImageWorld.mockResolvedValueOnce({
      ...SAMPLE_WORLD,
      status: "building",
      design_job_id: null,
      reviews: {
        tables: true,
        tools: true,
        personal_data: true,
        relationships: true,
      },
    });

    renderDrawer();
    openContainerImageForm();

    const retryBtn = await screen.findByRole("button", {
      name: "Building…",
    });
    expect(retryBtn).toBeEnabled();
    expect(
      screen.getByRole("checkbox", { name: "Tables: Looks right" }),
    ).toBeEnabled();
  });

  it("resumes a building or stopped inspection with direct Open environment links", async () => {
    sessionStorage.setItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY, "img-world-1");
    getImageWorld.mockResolvedValueOnce({
      ...SAMPLE_WORLD,
      status: "building",
      design_job_id: "job-building-2",
      reviews: {
        tables: true,
        tools: true,
        personal_data: true,
        relationships: true,
      },
    });

    renderDrawer();
    openContainerImageForm();

    const openBtn = await screen.findByRole("button", {
      name: "Open environment",
    });
    expect(screen.getByRole("button", { name: "Building…" })).toBeDisabled();
    expect(
      screen.getByRole("checkbox", { name: "Tables: Looks right" }),
    ).toBeDisabled();
    fireEvent.click(openBtn);
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/job-building-2",
    );
  });

  it("shows Last build stopped link when previous build failed and allows re-building", async () => {
    sessionStorage.setItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY, "img-world-1");
    getImageWorld.mockResolvedValueOnce({
      ...SAMPLE_WORLD,
      status: "inspected",
      design_job_id: "job-prev-9",
      checks: { ...NOT_RUN_CHECKS, starts_from_pinned_image: "failed" },
      check_details: {
        starts_from_pinned_image: "The pinned digest could not be confirmed.",
      },
      checks_passed: 0,
      checks_ran: true,
      reviews: {
        tables: true,
        tools: true,
        personal_data: true,
        relationships: true,
      },
    });

    renderDrawer();
    openContainerImageForm();

    const openStoppedBtn = await screen.findByRole("button", {
      name: "Last build stopped — open it",
    });
    expect(
      screen.getByRole("button", { name: "Build environment" }),
    ).toBeEnabled();
    const checksTitle = screen.getByText("6. Checks (0 of 4 passed)");
    expect(
      screen
        .getByText(/^5\. Relationships/)
        .compareDocumentPosition(checksTitle) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    const failedRow = screen
      .getByRole("list", { name: "Checks" })
      .querySelector('[data-stage-id="starts_from_pinned_image"]');
    expect(failedRow).toHaveAttribute("data-stage-status", "failed");
    expect(
      screen.getByText("The pinned digest could not be confirmed."),
    ).toBeInTheDocument();
    fireEvent.click(openStoppedBtn);
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/job-prev-9",
    );
  });

  it("shows PublishedWorldBanner and Re-inspect action for published inspections", async () => {
    sessionStorage.setItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY, "img-world-1");
    getImageWorld.mockResolvedValueOnce({
      ...SAMPLE_WORLD,
      status: "published",
      design_job_id: "job-done-3",
      release_digest: RELEASE_DIGEST,
      starter_scenario_count: 6,
      reviews: {
        tables: true,
        tools: true,
        personal_data: true,
        relationships: true,
      },
    });

    renderDrawer();
    openContainerImageForm();

    expect(await screen.findByText("6 starter scenarios")).toBeInTheDocument();
    expect(screen.getByText("Dec 3, 2026")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Published" })).toBeDisabled();
    fireEvent.click(
      screen.getByRole("button", { name: "Re-inspect a new digest" }),
    );
    expect(screen.queryByText("2. Tables (2)")).toBeNull();
    expect(screen.getByRole("textbox", { name: "Image" })).toHaveValue("");
    expect(
      screen.getByRole("textbox", { name: "World name (optional)" }),
    ).toHaveValue("returns_desk");
  });

  it("Refusal 1 (notfound): stops stepper at resolve_digest and explains image or digest not found", async () => {
    inspectImageWorld.mockRejectedValueOnce({
      response: {
        data: {
          error: "image_not_found",
          message:
            "Manifest sha256:0123... was not found in ghcr.io/acme/returns-desk.",
          failed_stage: "resolve_digest",
        },
      },
    });

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));

    expect(
      await screen.findByText("Image or digest not found"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Check the registry path and @sha256: digest/i),
    ).toBeInTheDocument();
    const resolveItem = screen.getByText("Resolve pinned digest").closest("li");
    expect(resolveItem).toHaveAttribute("data-stage-status", "failed");
  });

  it("Refusal 2 (runtime): stops stepper at detect_runtime and names all 3 supported runtimes", async () => {
    inspectImageWorld.mockRejectedValueOnce({
      response: {
        data: {
          error: "runtime_unsupported",
          message:
            "Detected Go gRPC server without a supported database adapter.",
          failed_stage: "detect_runtime",
          supported_runtimes: ["postgres_rest", "mysql_rest", "sqlite_mcp"],
        },
      },
    });

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));

    expect(await screen.findByText("Unsupported runtime")).toBeInTheDocument();
    expect(
      screen.getByText(/Postgres \+ REST, MySQL \+ REST and SQLite \+ MCP/),
    ).toBeInTheDocument();
    const detectItem = screen
      .getByText("Detect supported runtime")
      .closest("li");
    expect(detectItem).toHaveAttribute("data-stage-status", "failed");
    expect(detectItem).toHaveTextContent(/— failed/);
  });

  it("Refusal 3 (network): stops stepper at inspect_schema and explains outbound network refusal", async () => {
    inspectImageWorld.mockRejectedValueOnce({
      response: {
        data: {
          error: "network_refused",
          message:
            "Image attempted outbound TCP connection to api.stripe.com:443.",
          failed_stage: "inspect_schema",
        },
      },
    });

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));

    expect(
      await screen.findByText("Network access refused during inspection"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /outbound network access disabled and cannot reach external services/i,
      ),
    ).toBeInTheDocument();
    const schemaItem = screen
      .getByText("Read schema, tools & personal data")
      .closest("li");
    expect(schemaItem).toHaveAttribute("data-stage-status", "failed");
  });

  it("Refusal 4 (timeout): stops stepper at inspect_schema and retries via Try again button", async () => {
    inspectImageWorld
      .mockRejectedValueOnce({
        response: {
          data: {
            error: "inspection_timeout",
            message: "Container did not become ready within 60 seconds.",
            failed_stage: "inspect_schema",
            retryable: true,
          },
        },
      })
      .mockResolvedValueOnce(SAMPLE_WORLD);

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));

    expect(await screen.findByText("Inspection timed out")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));

    expect(await screen.findByText("2. Tables (2)")).toBeInTheDocument();
    expect(inspectImageWorld).toHaveBeenCalledTimes(2);
  });

  it("Refusal 5 (private): opens inline read-only credentials, retries with auth, clears state, and leaks nothing to storage", async () => {
    inspectImageWorld
      .mockRejectedValueOnce({
        response: {
          data: {
            error: "private_registry_auth_required",
            message: "Registry returned 401 Unauthorized.",
            failed_stage: "verify_access",
            needs_registry_auth: true,
          },
        },
      })
      .mockResolvedValueOnce(SAMPLE_WORLD);

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));

    expect(
      await screen.findByText("Private registry — read-only access required"),
    ).toBeInTheDocument();
    const verifyItem = screen.getByText("Verify registry access").closest("li");
    expect(verifyItem).toHaveAttribute("data-stage-status", "failed");

    const usernameInput = screen.getByLabelText("Registry username");
    const tokenInput = screen.getByLabelText("Read-only token");
    const retryAuthBtn = screen.getByRole("button", {
      name: "Retry with read-only access",
    });
    expect(tokenInput).toHaveAttribute("type", "password");
    expect(retryAuthBtn).toBeDisabled();

    // Entering ONLY a username keeps retry disabled and never submits an empty token
    fireEvent.change(usernameInput, { target: { value: "ci-bot" } });
    expect(retryAuthBtn).toBeDisabled();
    fireEvent.click(retryAuthBtn);
    expect(inspectImageWorld).toHaveBeenCalledTimes(1);

    fireEvent.change(tokenInput, { target: { value: "ghp_secret_readonly" } });
    expect(retryAuthBtn).toBeEnabled();
    fireEvent.click(retryAuthBtn);

    expect(await screen.findByText("2. Tables (2)")).toBeInTheDocument();
    expect(inspectImageWorld).toHaveBeenNthCalledWith(2, {
      image_ref: PINNED_IMAGE,
      runtime: "auto",
      name: undefined,
      registry_auth: { username: "ci-bot", token: "ghp_secret_readonly" },
    });

    // Zero storage leak: credentials are NEVER written to sessionStorage or localStorage
    expect(JSON.stringify(sessionStorage)).not.toContain("ghp_secret_readonly");
    expect(JSON.stringify(sessionStorage)).not.toContain("ci-bot");
    expect(JSON.stringify(localStorage)).not.toContain("ghp_secret_readonly");
    expect(JSON.stringify(localStorage)).not.toContain("ci-bot");

    // Reopening collapsible credentials toggle confirms React state was wiped clean
    fireEvent.click(
      screen.getByRole("button", {
        name: "Private registry credentials (read-only)",
      }),
    );
    expect(screen.getByLabelText("Registry username")).toHaveValue("");
    expect(screen.getByLabelText("Read-only token")).toHaveValue("");
  });

  it("doesn't move someone who left before the build was accepted", async () => {
    sessionStorage.setItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY, "img-world-1");
    getImageWorld.mockResolvedValueOnce({
      ...SAMPLE_WORLD,
      reviews: {
        tables: true,
        tools: true,
        personal_data: true,
        relationships: true,
      },
    });
    let answer;
    buildImageWorld.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const { unmount } = renderDrawer();
    openContainerImageForm();
    // Build stays disabled until the saved inspection has been read back.
    await screen.findByText("2. Tables (2)");
    const build = screen.getByRole("button", { name: "Build environment" });
    await waitFor(() => expect(build).toBeEnabled());
    fireEvent.click(build);
    await waitFor(() => expect(buildImageWorld).toHaveBeenCalled());
    expect(
      screen.getByRole("button", { name: "Starting build…" }),
    ).toBeDisabled();

    unmount();
    answer({ job: { job_id: "design-job-1" } });
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });

    expect(mocks.navigate).not.toHaveBeenCalled();
  });

  it("shows server errors cleanly for review and publish failures", async () => {
    inspectImageWorld.mockResolvedValueOnce(SAMPLE_WORLD);
    reviewImageWorld.mockRejectedValueOnce({
      response: { data: { detail: "Inspection is locked for review." } },
    });

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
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

    const allReviewedWorld = {
      ...SAMPLE_WORLD,
      reviews: {
        tables: true,
        tools: true,
        personal_data: true,
        relationships: true,
      },
    };
    reviewImageWorld.mockResolvedValueOnce(allReviewedWorld);
    buildImageWorld.mockRejectedValueOnce({
      response: {
        status: 409,
        data: { detail: "Re-inspect this container image before building." },
      },
    });
    fireEvent.click(tablesCheckbox);
    const buildBtn = await screen.findByRole("button", {
      name: "Build environment",
    });
    await waitFor(() => expect(buildBtn).toBeEnabled());
    fireEvent.click(buildBtn);
    expect(
      await screen.findByText(
        "Re-inspect this container image before building.",
      ),
    ).toBeInTheDocument();
    expect(buildBtn).toBeEnabled();
  });

  it("clears stale inspection results on image edit while preserving world on rename", async () => {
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

    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: NEW_IMAGE },
    });
    expect(screen.queryByText("2. Tables (2)")).toBeNull();
    expect(sessionStorage.getItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY)).toBeNull();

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

  it("disables Build environment when unticking a review", async () => {
    const allReviewedWorld = {
      ...SAMPLE_WORLD,
      reviews: {
        tables: true,
        tools: true,
        personal_data: true,
        relationships: true,
      },
    };
    inspectImageWorld.mockResolvedValue(allReviewedWorld);
    reviewImageWorld.mockResolvedValue({
      ...SAMPLE_WORLD,
      status: "inspected",
      reviews: {
        tables: false,
        tools: true,
        personal_data: true,
        relationships: true,
      },
    });

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));

    const buildBtn = await screen.findByRole("button", {
      name: "Build environment",
    });
    expect(buildBtn).toBeEnabled();

    fireEvent.click(
      screen.getByRole("checkbox", { name: "Tables: Looks right" }),
    );
    await waitFor(() =>
      expect(reviewImageWorld).toHaveBeenCalledWith("img-world-1", {
        section: "tables",
        approved: false,
      }),
    );
    await waitFor(() => expect(buildBtn).toBeDisabled());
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
      expect(getImageWorld).toHaveBeenCalledWith("img-world-1", {
        signal: expect.any(AbortSignal),
      }),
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

  it("maps specific refusal titles for image_digest_mismatch and container_image_worlds_disabled", async () => {
    inspectImageWorld
      .mockRejectedValueOnce({
        response: {
          data: {
            error: "image_digest_mismatch",
            message: "Manifest digest sha256:beef did not match pinned digest.",
          },
        },
      })
      .mockRejectedValueOnce({
        response: {
          data: {
            error: "container_image_worlds_disabled",
            message: "Feature flag is off.",
          },
        },
      });

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
    });

    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));
    expect(
      await screen.findByText("Image digest mismatch"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Resolve pinned digest").closest("li"),
    ).toHaveAttribute("data-stage-status", "failed");

    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));
    expect(
      await screen.findByText("Container image worlds unavailable"),
    ).toBeInTheDocument();
  });

  it("preserves default What we didn't read guarantees when server returns partial not_read items", async () => {
    inspectImageWorld.mockResolvedValueOnce({
      ...SAMPLE_WORLD,
      not_read: [
        {
          id: "custom_audit",
          label: "External billing webhooks",
          detail:
            "Outbound webhook handlers are not executed during inspection.",
        },
      ],
    });

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: PINNED_IMAGE },
    });
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));

    expect(await screen.findByText("What we didn't read")).toBeInTheDocument();
    expect(screen.getByText("Table row values")).toBeInTheDocument();
    expect(
      screen.getByText("Runtime secrets & environment variables"),
    ).toBeInTheDocument();
    expect(screen.getByText("External billing webhooks")).toBeInTheDocument();
  });

  it("supports initialContainerImage prefill for manual re-inspect launch", async () => {
    renderDrawer({
      way: "container-image",
      initialContainerImage: {
        worldName: "returns_desk",
        runtime: "mysql_rest",
      },
    });

    expect(
      await screen.findByRole("textbox", { name: "World name (optional)" }),
    ).toHaveValue("returns_desk");
    expect(screen.getByRole("combobox", { name: "Runtime" })).toHaveTextContent(
      "MySQL database + REST API",
    );
  });

  it("forwards optional supplied OpenAPI and schema_sql and renders Supplied badges in review", async () => {
    inspectImageWorld.mockResolvedValueOnce({
      ...SAMPLE_WORLD,
      artifact_sources: { tables: "supplied", tools: "supplied" },
    });

    renderDrawer();
    openContainerImageForm();
    fireEvent.change(screen.getByRole("textbox", { name: "Image" }), {
      target: { value: "ghcr.io/acme/returns-desk:v1.2" },
    });
    fireEvent.click(
      screen.getByRole("button", {
        name: "Supply OpenAPI, schema, or MCP tools (optional)",
      }),
    );
    fireEvent.change(
      screen.getByRole("textbox", { name: "Supplied OpenAPI spec" }),
      { target: { value: "openapi: '3.0.3'\npaths: {}\n" } },
    );
    fireEvent.change(
      screen.getByRole("textbox", { name: "Supplied SQL schema" }),
      { target: { value: "CREATE TABLE items (id SERIAL PRIMARY KEY);" } },
    );
    fireEvent.click(screen.getByRole("button", { name: "Inspect image" }));

    expect(await screen.findByText("2. Tables (2)")).toBeInTheDocument();
    expect(inspectImageWorld).toHaveBeenCalledWith({
      image_ref: "ghcr.io/acme/returns-desk:v1.2",
      runtime: "auto",
      name: undefined,
      openapi_spec: "openapi: '3.0.3'\npaths: {}\n",
      schema_sql: "CREATE TABLE items (id SERIAL PRIMARY KEY);",
    });
    expect(screen.getAllByText("Supplied").length).toBeGreaterThanOrEqual(2);
    expect(
      screen.getByText(/Supplied schema \(not found in image\)/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Supplied specification \(not found in image\)/i),
    ).toBeInTheDocument();
  });
});
