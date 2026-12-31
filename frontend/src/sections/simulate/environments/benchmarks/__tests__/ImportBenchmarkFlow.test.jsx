import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { render } from "src/utils/test-utils";
import ImportBenchmarkDialog from "../ImportBenchmarkDialog";
import ParityCheckStep from "../ParityCheckStep";

const navigate = vi.fn();
const axiosGet = vi.fn();
const axiosPost = vi.fn();
const enqueueSnackbar = vi.hoisted(() => vi.fn());

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => enqueueSnackbar(...args),
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => navigate };
});

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => axiosGet(...args),
    post: (...args) => axiosPost(...args),
  },
}));

const makeParityRows = ({ mismatchTask = null } = {}) =>
  Array.from({ length: 20 }, (_, idx) => {
    const task = `tbench-${String(idx + 1).padStart(3, "0")}`;
    const isKnownFailure = task === "tbench-007";
    const isMismatch = task === mismatchTask;
    return {
      task,
      upstream: isKnownFailure ? "fail" : "pass",
      hosted: isKnownFailure || isMismatch ? "fail" : "pass",
      match: !isMismatch,
      known_failure: isKnownFailure,
    };
  });

// Exact canonical Django serializer shapes for GET /simulate/api/harness-benchmarks/
const CATALOG = [
  {
    id: "terminal-bench",
    name: "Terminal-Bench",
    family: "terminal",
    domain: "CLI & DevOps",
    category: "terminal_cli",
    modality: "text",
    agent_type: "chat",
    description:
      "End-to-end terminal engineering tasks scored by upstream test scripts.",
    summary:
      "End-to-end terminal engineering tasks scored by upstream test scripts.",
    upstream: "laude-institute/terminal-bench",
    upstream_url: "https://github.com/laude-institute/terminal-bench",
    license: "Apache-2.0",
    default_revision: "v0.2.1",
    latest_revision: "v0.2.2",
    available_revisions: [
      {
        revision: "v0.2.1",
        label: "v0.2.1 (default)",
        release_prefix: "tbench-0.2.1",
        released_at: "2026-09-01",
      },
      {
        revision: "v0.2.2",
        label: "v0.2.2 (latest)",
        release_prefix: "tbench-0.2.2",
        released_at: "2026-11-15",
      },
    ],
    grader_kind: "pytest_upstream",
    grader_label: "Terminal-Bench pytest harness",
    metric_name: "pass@1",
    default_repeats: 1,
    upstream_total_tasks: 80,
    default_splits: { train: 0, test: 80 },
    test_only: true,
    rl_allowed: false,
    rl_message: "Scores agents, never trains them.",
    access_status: "available",
    access_label: "Public",
    access_note: "",
    default_runtime_config: { max_turns: 30, timeout_seconds: 180 },
    upstream_runtime_config: { max_turns: 50, timeout_seconds: 300 },
    known_failure_task: "tbench-007",
    sample_tasks: ["tbench-001", "tbench-007", "tbench-020"],
    subset_presets: [
      {
        id: "core-20",
        label: "Subset · 20 of 80 tasks",
        size: 20,
        splits: { train: 0, test: 20 },
      },
    ],
    determinism: "deterministic",
    deterministic_checks: ["pytest_exit_code", "filesystem_assertions"],
    llm_judged_checks: [],
    determinism_note: "",
    non_deterministic_pinning: null,
  },
  {
    id: "tau2-bench",
    name: "τ²-bench",
    family: "tau2",
    domain: "Dual-control Support",
    category: "customer_service",
    modality: "text",
    agent_type: "chat",
    description:
      "Dual-control customer support benchmark with DB and NL assertions.",
    summary:
      "Dual-control customer support benchmark with DB and NL assertions.",
    upstream: "sierra-research/tau2-bench",
    upstream_url: "https://github.com/sierra-research/tau2-bench",
    license: "MIT",
    default_revision: "v0.4.0",
    latest_revision: "v0.4.0",
    available_revisions: [
      {
        revision: "v0.4.0",
        label: "v0.4.0 (default)",
        release_prefix: "tau2-0.4.0",
        released_at: "2026-10-01",
      },
    ],
    grader_kind: "tau2_hybrid",
    grader_label: "τ²-bench hybrid grader",
    metric_name: "pass^k",
    default_repeats: 4,
    upstream_total_tasks: 114,
    default_splits: { train: 0, test: 114 },
    test_only: true,
    rl_allowed: false,
    rl_message: "Scores agents, never trains them.",
    access_status: "available",
    access_label: "Public",
    access_note: "",
    default_runtime_config: { max_turns: 30, timeout_seconds: 300 },
    upstream_runtime_config: { max_turns: 30, timeout_seconds: 300 },
    known_failure_task: "retail-17",
    sample_tasks: ["retail-01", "retail-17"],
    subset_presets: [],
    determinism: "pinned_nondeterministic",
    deterministic_checks: ["database_state_hash", "expected_tool_calls"],
    llm_judged_checks: ["nl_policy_assertion", "communicate_info_check"],
    determinism_note:
      "Database state hashes and tool calls are deterministic; natural-language assertion checks use a pinned LLM judge and are not bit-identical.",
    non_deterministic_pinning: {
      judge_model_id: "gpt-4.1-2025-04-14",
      temperature: 0,
      seed: 42,
      judge_prompt_digest: "sha256:9f86d081",
      repeats: 4,
    },
  },
  {
    id: "org-private-suite",
    name: "Org Private Evaluation Suite",
    family: "private",
    domain: "Org Private",
    modality: "text",
    agent_type: "chat",
    description: "Private team benchmark returned dynamically for this org.",
    summary: "Private team benchmark returned dynamically for this org.",
    upstream: "customer-org/private-evals",
    upstream_url: "https://github.com/customer-org/private-evals",
    license: "Proprietary",
    default_revision: "v1.0.0",
    latest_revision: "v1.0.0",
    available_revisions: [
      {
        revision: "v1.0.0",
        label: "v1.0.0",
        release_prefix: "org-1.0.0",
        released_at: "2026-08-01",
      },
    ],
    grader_kind: "custom",
    grader_label: "Org grader",
    metric_name: "pass@1",
    default_repeats: 1,
    upstream_total_tasks: 40,
    default_splits: { train: 20, test: 20 },
    test_only: false,
    rl_allowed: true,
    rl_message: "",
    access_status: "needs_access",
    access_label: "Listed · Needs access",
    access_note:
      "Request repository access from your workspace admin to import this benchmark.",
    default_runtime_config: { max_turns: 20, timeout_seconds: 120 },
    upstream_runtime_config: { max_turns: 20, timeout_seconds: 120 },
    known_failure_task: "retail-17",
    sample_tasks: [],
    subset_presets: [],
    determinism: "deterministic",
    deterministic_checks: [],
    llm_judged_checks: [],
    determinism_note: "",
    non_deterministic_pinning: null,
  },
];

const IMPORT_CREATED = {
  id: "imp-1",
  benchmark_id: "terminal-bench",
  benchmark_name: "Terminal-Bench",
  upstream: "laude-institute/terminal-bench",
  upstream_url: "https://github.com/laude-institute/terminal-bench",
  upstream_revision: "v0.2.1",
  license: "Apache-2.0",
  grader_kind: "pytest_upstream",
  grader_label: "Terminal-Bench pytest harness",
  metric_name: "pass@1",
  repeats: 1,
  status: "configured",
  release_id: "tbench-0.2.1-sub20",
  name: "Terminal-Bench",
  task_selection_mode: "subset",
  is_subset: true,
  subset_label: "Subset · 20 of 80 tasks",
  selected_task_ids: [],
  selected_task_count: 20,
  upstream_total_tasks: 80,
  splits: { train: 0, test: 20 },
  test_only: true,
  rl_allowed: false,
  rl_message: "Scores agents, never trains them.",
  runtime_config: { max_turns: 30, timeout_seconds: 180 },
  parity_matched: false,
  determinism: "deterministic",
  deterministic_checks: ["pytest_exit_code", "filesystem_assertions"],
  llm_judged_checks: [],
  determinism_note: "",
  non_deterministic_pinning: null,
  parity: null,
  locked_release: null,
  environment_id: null,
  supersedes_environment_id: null,
};

const PARITY_FAILED = {
  ...IMPORT_CREATED,
  status: "parity_failed",
  parity_matched: false,
  parity: {
    matched: 19,
    total: 20,
    is_matched: false,
    known_failures: 1,
    known_failure_task: "tbench-007",
    known_failure_matched: true,
    reference_agent: "gpt-4o-ref",
    verification_mode: "pinned_reference_fixture",
    fixture_digest: "sha256:abc123",
    rows: makeParityRows({ mismatchTask: "tbench-020" }),
    mismatch: {
      task: "tbench-020",
      why: "Hosted max_turns (30) is lower than upstream (50), cutting the task short.",
      fix_action: "raise_limit_to_match",
      fix_label: "Raise limit to match",
      config_key: "max_turns",
      current_value: 30,
      upstream_value: 50,
    },
  },
};

const PARITY_PASSED = {
  ...IMPORT_CREATED,
  status: "parity_passed",
  parity_matched: true,
  runtime_config: { max_turns: 50, timeout_seconds: 300 },
  parity: {
    matched: 20,
    total: 20,
    is_matched: true,
    known_failures: 1,
    known_failure_task: "tbench-007",
    known_failure_matched: true,
    reference_agent: "gpt-4o-ref",
    verification_mode: "pinned_reference_fixture",
    fixture_digest: "sha256:abc123",
    rows: makeParityRows(),
    mismatch: null,
  },
};

const LOCKED_RESULT = {
  ...PARITY_PASSED,
  status: "locked",
  environment_id: "env-tbench-locked-1",
  locked_release: { release_id: "tbench-0.2.1-sub20" },
};

const renderDialog = (props = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ImportBenchmarkDialog open onClose={vi.fn()} {...props} />
    </QueryClientProvider>,
  );
};

function createDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("ImportBenchmarkDialog (3-step T26 flow)", () => {
  beforeEach(() => {
    navigate.mockReset();
    axiosGet.mockReset();
    axiosPost.mockReset();
    enqueueSnackbar.mockReset();
    axiosGet.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/") {
        return Promise.resolve({ data: { results: CATALOG } });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });
  });

  it("closes straight away before anything is chosen", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    renderDialog({ onClose });
    expect(await screen.findByText("Terminal-Bench")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Discard this import?")).toBeNull();
  });

  it("asks before discarding progress when closed by Escape, the X or Cancel", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    renderDialog({ onClose });
    expect(await screen.findByText("Terminal-Bench")).toBeInTheDocument();
    await user.click(
      screen.getByRole("radio", { name: "Select Terminal-Bench" }),
    );

    // Escape (the same close path as a click outside the drawer).
    await user.keyboard("{Escape}");
    expect(await screen.findByText("Discard this import?")).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();

    // Keeping it leaves the choice in place.
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByText("Discard this import?")).toBeNull(),
    );
    expect(
      screen.getByRole("radio", { name: "Select Terminal-Bench" }),
    ).toBeChecked();

    // The X asks too, and Discard closes.
    await user.click(screen.getByRole("button", { name: "Close" }));
    await user.click(await screen.findByRole("button", { name: "Discard" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("closes straight away once the import is saved on the server", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    axiosPost.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/imports/") {
        return Promise.resolve({ data: IMPORT_CREATED });
      }
      if (
        url === "/simulate/api/harness-benchmarks/imports/imp-1/parity-check/"
      ) {
        return Promise.resolve({ data: PARITY_FAILED });
      }
      return Promise.reject(new Error(`Unexpected POST ${url}`));
    });
    renderDialog({ onClose });

    await user.click(
      await screen.findByRole("radio", { name: "Select Terminal-Bench" }),
    );
    await user.click(screen.getByRole("button", { name: "Continue" }));
    await user.click(screen.getByRole("button", { name: "Continue to check" }));
    expect(await screen.findByText("Not matched")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Discard this import?")).toBeNull();
  });

  it("walks through all 3 steps: Choose (including org-scoped private repo disabled), Version & subset, Parity fail -> fix -> match, and Lock", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();

    axiosPost.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/imports/") {
        return Promise.resolve({ data: IMPORT_CREATED });
      }
      if (
        url === "/simulate/api/harness-benchmarks/imports/imp-1/parity-check/"
      ) {
        return Promise.resolve({ data: PARITY_FAILED });
      }
      if (
        url === "/simulate/api/harness-benchmarks/imports/imp-1/parity-fix/"
      ) {
        return Promise.resolve({ data: PARITY_PASSED });
      }
      if (url === "/simulate/api/harness-benchmarks/imports/imp-1/lock/") {
        return Promise.resolve({ data: LOCKED_RESULT });
      }
      return Promise.reject(new Error(`Unexpected POST ${url}`));
    });

    renderDialog({ onClose });

    // Screen 2: Choose step renders live API catalog with upstream, license, grader, and private access state.
    expect(await screen.findByText("Terminal-Bench")).toBeInTheDocument();
    expect(
      screen.getByText("laude-institute/terminal-bench"),
    ).toBeInTheDocument();
    expect(screen.getByText("Apache-2.0")).toBeInTheDocument();

    // Org-scoped private repo benchmark rendered strictly from API response, disabled.
    expect(
      screen.getByText("Org Private Evaluation Suite"),
    ).toBeInTheDocument();
    expect(screen.getByText("customer-org/private-evals")).toBeInTheDocument();
    expect(screen.getByText("Listed · Needs access")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Request repository access from your workspace admin to import this benchmark.",
      ),
    ).toBeInTheDocument();
    const privateRadio = screen.getByRole("radio", {
      name: "Select Org Private Evaluation Suite",
    });
    expect(privateRadio).toBeDisabled();
    expect(screen.getByRole("button", { name: "Continue" })).toBeDisabled();

    // Select Terminal-Bench and continue to Step 2.
    await user.click(
      screen.getByRole("radio", { name: "Select Terminal-Bench" }),
    );
    await user.click(screen.getByRole("button", { name: "Continue" }));

    // Screen 3: Version and tasks — switch to Subset and verify preset.size (20) + explicit warning callout.
    await user.click(screen.getByLabelText("Subset of tasks"));
    expect(
      screen.getByText(
        "Subset · 20 of 80 tasks — scores are for this subset, not the full benchmark",
      ),
    ).toBeInTheDocument();

    // Proceed to Check step (creates import and immediately runs parity check).
    await user.click(screen.getByRole("button", { name: "Continue to check" }));

    await waitFor(() => {
      expect(axiosPost).toHaveBeenCalledWith(
        "/simulate/api/harness-benchmarks/imports/",
        expect.objectContaining({
          benchmark_id: "terminal-bench",
          upstream_revision: "v0.2.1",
          task_selection_mode: "subset",
          subset_size: 20,
          repeats: 1,
        }),
      );
    });
    expect(axiosPost).toHaveBeenCalledWith(
      "/simulate/api/harness-benchmarks/imports/imp-1/parity-check/",
      {},
    );

    // Screen 4: Check — Not matched (19/20), mismatch alert, 20-row reference table with known failure, Lock release disabled.
    expect(await screen.findByText("Not matched")).toBeInTheDocument();
    const alert = screen.getByRole("alert");
    expect(
      within(alert).getByText("tbench-020 scores differently here"),
    ).toBeInTheDocument();
    expect(
      within(alert).getByText(
        "Hosted max_turns (30) is lower than upstream (50), cutting the task short.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("known failure")).toBeInTheDocument();
    expect(screen.getByText("Pass → Fail")).toBeInTheDocument();
    expect(screen.getByText("Showing 20 of 20 tasks.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Lock release" })).toBeDisabled();

    // Click "Raise limit to match" -> Screen 5: Matched (20/20 with 1 known failure).
    await user.click(
      within(alert).getByRole("button", { name: "Raise limit to match" }),
    );
    expect(axiosPost).toHaveBeenCalledWith(
      "/simulate/api/harness-benchmarks/imports/imp-1/parity-fix/",
      { action: "raise_limit_to_match" },
    );

    expect(await screen.findByText("Matched")).toBeInTheDocument();
    expect(
      screen.getByText(
        /20 of 20 tasks score the same as upstream on gpt-4o-ref, including 1 known failure/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();

    // Continue to Lock step (Screen 6).
    // Check and lock share step 3: the Lock section shows under the check.
    expect(
      screen.getByRole("region", { name: "Lock as a release" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Lock release" })).toBeEnabled();

    expect(await screen.findByText("tbench-0.2.1-sub20")).toBeInTheDocument();
    expect(screen.getByText("Test-only")).toBeInTheDocument();
    expect(
      screen.getByText("Scores agents, never trains them."),
    ).toBeInTheDocument();
    expect(screen.getByText("Apache-2.0")).toBeInTheDocument();
    expect(screen.getByText("1 (pass@1)")).toBeInTheDocument();
    expect(screen.getByText("Matched")).toBeInTheDocument();

    // Lock release -> navigates to locked environment workspace.
    await user.click(screen.getByRole("button", { name: "Lock release" }));
    await waitFor(() => {
      expect(axiosPost).toHaveBeenCalledWith(
        "/simulate/api/harness-benchmarks/imports/imp-1/lock/",
        { name: "Terminal-Bench" },
      );
    });
    expect(onClose).toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/env-tbench-locked-1",
    );
  });

  it("allows Re-run check in place if the first parity check fails with an error", async () => {
    const user = userEvent.setup();
    let checkAttempt = 0;

    axiosPost.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/imports/") {
        return Promise.resolve({ data: IMPORT_CREATED });
      }
      if (
        url === "/simulate/api/harness-benchmarks/imports/imp-1/parity-check/"
      ) {
        checkAttempt += 1;
        if (checkAttempt === 1) {
          return Promise.reject(new Error("Temporary sandbox error"));
        }
        return Promise.resolve({ data: PARITY_PASSED });
      }
      return Promise.reject(new Error(`Unexpected POST ${url}`));
    });

    renderDialog();
    await user.click(
      await screen.findByRole("radio", { name: "Select Terminal-Bench" }),
    );
    await user.click(screen.getByRole("button", { name: "Continue" }));
    await user.click(screen.getByRole("button", { name: "Continue to check" }));

    expect(
      await screen.findByText("Temporary sandbox error"),
    ).toBeInTheDocument();
    const rerunBtn = screen.getByRole("button", { name: "Re-run check" });
    expect(rerunBtn).toBeEnabled();

    await user.click(rerunBtn);
    expect(await screen.findByText("Matched")).toBeInTheDocument();
  });

  it("hides Back button on Step 2 and requires fresh Step 3 parity check when launched from an upstream update row", async () => {
    const user = userEvent.setup();
    const updateCreated = {
      ...IMPORT_CREATED,
      id: "imp-upd-2",
      upstream_revision: "v0.2.2",
      release_id: "tbench-0.2.2",
      task_selection_mode: "all",
      is_subset: false,
      subset_label: null,
      supersedes_environment_id: "env-old-1",
    };
    const updateMatched = {
      ...updateCreated,
      status: "parity_passed",
      parity_matched: true,
      parity: PARITY_PASSED.parity,
    };

    axiosPost.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/imports/") {
        return Promise.resolve({ data: updateCreated });
      }
      if (
        url ===
        "/simulate/api/harness-benchmarks/imports/imp-upd-2/parity-check/"
      ) {
        return Promise.resolve({ data: updateMatched });
      }
      return Promise.reject(new Error(`Unexpected POST ${url}`));
    });

    renderDialog({
      initialBenchmarkId: "terminal-bench",
      initialRevision: "v0.2.2",
      supersedesEnvironmentId: "env-old-1",
    });

    expect(
      await screen.findByText(
        "laude-institute/terminal-bench · Terminal-Bench pytest harness",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/requires a fresh score parity check/i),
    ).toBeInTheDocument();
    // Cannot navigate back to Step 1 to switch benchmarks during an upstream update.
    expect(screen.queryByRole("button", { name: "Back" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Lock release" })).toBeNull();

    await user.click(screen.getByRole("button", { name: "Continue to check" }));

    await waitFor(() => {
      expect(axiosPost).toHaveBeenCalledWith(
        "/simulate/api/harness-benchmarks/imports/",
        expect.objectContaining({
          benchmark_id: "terminal-bench",
          upstream_revision: "v0.2.2",
          supersedes_environment_id: "env-old-1",
        }),
      );
    });
    expect(axiosPost).toHaveBeenCalledWith(
      "/simulate/api/harness-benchmarks/imports/imp-upd-2/parity-check/",
      {},
    );
    expect(await screen.findByText("Matched")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Lock release" })).toBeEnabled();
  });

  it("shows honest pinned non-deterministic grader callout with both deterministic_checks and llm_judged_checks in Steps 3 & 4 for τ²-bench (test-only)", async () => {
    const user = userEvent.setup();
    const tau2Import = {
      id: "imp-tau2",
      benchmark_id: "tau2-bench",
      benchmark_name: "τ²-bench",
      upstream: "sierra-research/tau2-bench",
      upstream_url: "https://github.com/sierra-research/tau2-bench",
      upstream_revision: "v0.4.0",
      license: "MIT",
      grader_kind: "tau2_hybrid",
      grader_label: "τ²-bench hybrid grader",
      metric_name: "pass^k",
      repeats: 4,
      status: "parity_passed",
      release_id: "tau2-0.4.0",
      name: "τ²-bench",
      task_selection_mode: "all",
      is_subset: false,
      subset_label: null,
      selected_task_ids: [],
      selected_task_count: 114,
      upstream_total_tasks: 114,
      splits: { train: 0, test: 114 },
      test_only: true,
      rl_allowed: false,
      rl_message: "Scores agents, never trains them.",
      runtime_config: { max_turns: 30, timeout_seconds: 300 },
      parity_matched: true,
      determinism: "pinned_nondeterministic",
      deterministic_checks: ["database_state_hash", "expected_tool_calls"],
      llm_judged_checks: ["nl_policy_assertion", "communicate_info_check"],
      determinism_note:
        "Database state hashes and tool calls are deterministic; natural-language assertion checks use a pinned LLM judge and are not bit-identical.",
      non_deterministic_pinning: {
        judge_model_id: "gpt-4.1-2025-04-14",
        temperature: 0,
        seed: 42,
        judge_prompt_digest: "sha256:9f86d081",
        repeats: 4,
      },
      parity: PARITY_PASSED.parity,
      locked_release: null,
      environment_id: null,
      supersedes_environment_id: null,
    };

    axiosPost.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/imports/") {
        return Promise.resolve({
          data: { ...tau2Import, parity: null, parity_matched: false },
        });
      }
      if (
        url ===
        "/simulate/api/harness-benchmarks/imports/imp-tau2/parity-check/"
      ) {
        return Promise.resolve({ data: tau2Import });
      }
      return Promise.reject(new Error(`Unexpected POST ${url}`));
    });

    renderDialog();

    await user.click(
      await screen.findByRole("radio", { name: "Select τ²-bench" }),
    );
    await user.click(screen.getByRole("button", { name: "Continue" }));

    // Step 2: test-only benchmark renders "Test-only" once (chip) alongside pure split count.
    expect(screen.getAllByText(/Test-only/)).toHaveLength(1);
    expect(screen.getByText(/114 test/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Continue to check" }));

    // Step 3 Check displays both deterministic_checks and llm_judged_checks from API.
    const checkCallout = await screen.findByTestId(
      "grader-determinism-callout",
    );
    expect(
      within(checkCallout).getByText("Pinned non-deterministic grader"),
    ).toBeInTheDocument();
    expect(
      within(checkCallout).getByText(
        /database_state_hash, expected_tool_calls/,
      ),
    ).toBeInTheDocument();
    expect(
      within(checkCallout).getByText(
        /nl_policy_assertion, communicate_info_check/,
      ),
    ).toBeInTheDocument();
    expect(
      within(checkCallout).getByText(
        /judge_model_id=gpt-4\.1-2025-04-14 · temperature=0 · seed=42 · judge_prompt_digest=sha256:9f86d081 · repeats=4/,
      ),
    ).toBeInTheDocument();

    // Step 4 Lock also displays the same callout + consistent repeats metric ("4 (pass^4)")
    // and renders "Test-only" exactly once alongside pure split count ("114 test").
    const lockCallout = await screen.findByTestId("grader-determinism-callout");
    expect(
      within(lockCallout).getByText("Pinned non-deterministic grader"),
    ).toBeInTheDocument();
    expect(screen.getByText("4 (pass^4)")).toBeInTheDocument();
    expect(screen.getAllByText(/Test-only/)).toHaveLength(1);
    expect(screen.getByText("114 test")).toBeInTheDocument();
  });

  it("renders Live upstream world replay, source_mode, and validation split counts across Steps 1–4 for live upstream benchmarks", async () => {
    const user = userEvent.setup();
    const retailCatalogEntry = {
      id: "tau-bench-retail",
      name: "τ-bench Retail",
      family: "tau_bench",
      domain: "Retail Support",
      modality: "text",
      agent_type: "chat",
      description: "Live upstream τ-bench retail environment.",
      summary: "Live upstream τ-bench retail environment.",
      upstream: "sierra-research/tau-bench",
      upstream_url: "https://github.com/sierra-research/tau-bench",
      license: "MIT",
      source_mode: "upstream_checkout",
      world_runtime: "tau_bench_world",
      default_revision: "v0.1.0",
      latest_revision: "v0.1.0",
      available_revisions: [
        {
          revision: "v0.1.0",
          label: "v0.1.0 (default)",
          release_prefix: "taubench-retail-0.1.0",
          released_at: "2026-11-01",
        },
      ],
      grader_kind: "tau_bench_db_hash",
      grader_label: "τ-bench DB-hash verifier",
      metric_name: "pass^k",
      default_repeats: 4,
      upstream_total_tasks: 115,
      default_splits: { train: 500, validation: 20, test: 115 },
      test_only: false,
      rl_allowed: true,
      rl_message: "Train split available for RL training.",
      access_status: "available",
      access_label: "Public",
      access_note: "",
      default_runtime_config: { max_turns: 30, timeout_seconds: 300 },
      upstream_runtime_config: { max_turns: 30, timeout_seconds: 300 },
      known_failure_task: "retail-017",
      sample_tasks: ["retail-001", "retail-017"],
      subset_presets: [],
      determinism: "deterministic",
      deterministic_checks: ["database_state_hash"],
      llm_judged_checks: [],
      determinism_note: "",
      non_deterministic_pinning: null,
    };

    const retailImport = {
      id: "imp-retail",
      benchmark_id: "tau-bench-retail",
      benchmark_name: "τ-bench Retail",
      upstream: "sierra-research/tau-bench",
      upstream_url: "https://github.com/sierra-research/tau-bench",
      upstream_revision: "v0.1.0",
      license: "MIT",
      source_mode: "upstream_checkout",
      world_runtime: "tau_bench_world",
      grader_kind: "tau_bench_db_hash",
      grader_label: "τ-bench DB-hash verifier",
      metric_name: "pass^k",
      repeats: 4,
      status: "parity_passed",
      release_id: "taubench-retail-0.1.0",
      name: "τ-bench Retail",
      task_selection_mode: "all",
      is_subset: false,
      subset_label: null,
      selected_task_ids: [],
      selected_task_count: 115,
      upstream_total_tasks: 115,
      splits: { train: 500, validation: 20, test: 115 },
      test_only: false,
      rl_allowed: true,
      rl_message: "Train split available for RL training.",
      runtime_config: { max_turns: 30, timeout_seconds: 300 },
      parity_matched: true,
      determinism: "deterministic",
      deterministic_checks: ["database_state_hash"],
      llm_judged_checks: [],
      determinism_note: "",
      non_deterministic_pinning: null,
      parity: {
        ...PARITY_PASSED.parity,
        verification_mode: "live_upstream_world_replay",
        source_mode: "upstream_checkout",
        world_runtime: "tau_bench_world",
      },
      locked_release: null,
      environment_id: null,
      supersedes_environment_id: null,
    };

    axiosGet.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/") {
        return Promise.resolve({ data: { results: [retailCatalogEntry] } });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });
    axiosPost.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/imports/") {
        return Promise.resolve({
          data: { ...retailImport, parity: null, parity_matched: false },
        });
      }
      if (
        url ===
        "/simulate/api/harness-benchmarks/imports/imp-retail/parity-check/"
      ) {
        return Promise.resolve({ data: retailImport });
      }
      return Promise.reject(new Error(`Unexpected POST ${url}`));
    });

    renderDialog();

    // Step 1: real splits including Validation 20 and source_mode label.
    expect(await screen.findByText("τ-bench Retail")).toBeInTheDocument();
    expect(
      screen.getByText(/Train 500 · Validation 20 · Test 115/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Upstream checkout/)).toBeInTheDocument();

    await user.click(
      screen.getByRole("radio", { name: "Select τ-bench Retail" }),
    );
    await user.click(screen.getByRole("button", { name: "Continue" }));

    // Step 2: header metadata shows Splits & Source; All tasks radio label stays clean.
    expect(
      screen.getByRole("radio", { name: "All tasks (115 tasks)" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Upstream checkout/)).toBeInTheDocument();
    expect(
      screen.getByText(/Train 500 · Validation 20 · Test 115/),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Continue to check" }));

    // Step 3: Verification FactRow surfaces Live upstream world replay + human-readable world runtime.
    expect(
      await screen.findByText("Live upstream world replay"),
    ).toBeInTheDocument();
    expect(screen.getByText(/τ-bench world/)).toHaveAttribute(
      "data-world-runtime",
      "tau_bench_world",
    );

    // Step 4: Lock summary surfaces full splits including Validation 20 and Verification mode.
    expect(
      await screen.findByText("Train 500 · Validation 20 · Test 115"),
    ).toBeInTheDocument();
    expect(screen.getByText("Live upstream world replay")).toBeInTheDocument();
    expect(screen.getByText(/τ-bench world/)).toHaveAttribute(
      "data-world-runtime",
      "tau_bench_world",
    );
  });

  it("renders Live upstream world replay and honest E2B loading copy on ParityCheckStep", () => {
    const { rerender } = render(
      <ParityCheckStep
        importDetail={{
          id: "imp-initial",
          sourceMode: "pinned_archive",
          parity: null,
        }}
        checking
        fixing={false}
        onRerunCheck={vi.fn()}
        onApplyFix={vi.fn()}
      />,
    );

    expect(screen.getByRole("status")).toBeInTheDocument();
    expect(
      screen.getByText("Step 1 of 4 · Adapting tasks…"),
    ).toBeInTheDocument();

    rerender(
      <ParityCheckStep
        importDetail={{
          id: "imp-prov",
          sourceMode: "upstream_checkout",
          parityJobStatus: "provisioning",
          parity: null,
        }}
        checking
        fixing={false}
        onRerunCheck={vi.fn()}
        onApplyFix={vi.fn()}
      />,
    );

    expect(
      screen.getByText("Step 3 of 4 · Preparing the run environment…"),
    ).toBeInTheDocument();
    // The job's stage is a status badge, not a grey outlined chip.
    expect(screen.getByTestId("benchmark-job-status")).toHaveTextContent(
      "Provisioning",
    );
    expect(document.querySelector(".MuiChip-root")).toBeNull();

    rerender(
      <ParityCheckStep
        importDetail={{
          id: "imp-running",
          sourceMode: "upstream_checkout",
          parityJobStatus: "running",
          parity: null,
        }}
        checking
        fixing={false}
        onRerunCheck={vi.fn()}
        onApplyFix={vi.fn()}
      />,
    );

    expect(
      screen.getByText("Step 3 of 4 · Preparing the run environment…"),
    ).toBeInTheDocument();

    rerender(
      <ParityCheckStep
        importDetail={{
          id: "imp-live",
          benchmarkName: "τ-bench · Retail",
          upstream: "sierra-research/tau-bench",
          upstreamRevision: "59a200c",
          graderLabel: "τ-bench DB-hash grader",
          upstreamTotalTasks: 115,
          sourceMode: "pinned_archive",
          parity: {
            matched: 20,
            total: 20,
            isMatched: true,
            knownFailures: 1,
            referenceAgent: "gpt-4o-ref",
            verificationMode: "live_upstream_world_replay",
            worldRuntime: null,
            rows: [],
            mismatch: null,
          },
        }}
        checking={false}
        fixing={false}
        onRerunCheck={vi.fn()}
        onApplyFix={vi.fn()}
      />,
    );

    expect(screen.getByText("Live upstream world replay")).toBeInTheDocument();
  });

  it("collapses parity table to Task and Parity columns with a single tick mark for matches and inline diff for mismatches", () => {
    render(
      <ParityCheckStep
        importDetail={{
          id: "imp-compact",
          benchmarkName: "τ-bench · Retail",
          upstream: "sierra-research/tau-bench",
          upstreamRevision: "59a200c",
          graderLabel: "τ-bench DB-hash grader",
          upstreamTotalTasks: 115,
          sourceMode: "pinned_archive",
          parity: {
            matched: 2,
            total: 3,
            isMatched: false,
            knownFailures: 1,
            referenceAgent: "gpt-4o-ref",
            verificationMode: "live_upstream_world_replay",
            worldRuntime: null,
            rows: [
              {
                task: "retail_test_0",
                upstream: "pass",
                hosted: "pass",
                match: true,
                knownFailure: false,
              },
              {
                task: "retail_test_9",
                upstream: "fail",
                hosted: "fail",
                match: true,
                knownFailure: true,
              },
              {
                task: "retail_test_2",
                upstream: "pass",
                hosted: "fail",
                match: false,
                knownFailure: false,
              },
            ],
            mismatch: null,
          },
        }}
        checking={false}
        fixing={false}
        onRerunCheck={vi.fn()}
        onApplyFix={vi.fn()}
      />,
    );

    const headers = screen
      .getAllByRole("columnheader")
      .map((el) => el.textContent);
    expect(headers).toEqual(["Task", "Parity"]);
    expect(screen.queryByText("Upstream grader")).not.toBeInTheDocument();
    expect(screen.queryByText("Hosted here")).not.toBeInTheDocument();

    expect(
      screen.getByRole("img", {
        name: "Matched (Upstream: Pass · Hosted here: Pass)",
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("img", {
        name: "Matched (Upstream: Fail · Hosted here: Fail)",
      }),
    ).toBeInTheDocument();
    expect(screen.getByText("Pass → Fail")).toBeInTheDocument();
  });

  it("polls async E2B parity check (202 checking_parity -> Running parity in E2B sandbox -> parity_passed enables Lock release)", async () => {
    const user = userEvent.setup();
    const parityPoll = createDeferred();
    const checkingParity = {
      ...IMPORT_CREATED,
      status: "checking_parity",
      parity_job_id: "job-parity-1",
      parity_job_status: "running",
      job_failure: null,
    };
    const parityPassedE2b = {
      ...PARITY_PASSED,
      parity_job_id: "job-parity-1",
      parity_job_status: "completed",
      job_failure: null,
    };

    axiosGet.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/") {
        return Promise.resolve({ data: { results: CATALOG } });
      }
      if (url === "/simulate/api/harness-benchmarks/imports/imp-1/") {
        return parityPoll.promise;
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });
    axiosPost.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/imports/") {
        return Promise.resolve({ data: IMPORT_CREATED });
      }
      if (
        url === "/simulate/api/harness-benchmarks/imports/imp-1/parity-check/"
      ) {
        return Promise.resolve({ data: checkingParity });
      }
      return Promise.reject(new Error(`Unexpected POST ${url}`));
    });

    renderDialog();
    await user.click(
      await screen.findByRole("radio", { name: "Select Terminal-Bench" }),
    );
    await user.click(screen.getByRole("button", { name: "Continue" }));
    await user.click(screen.getByRole("button", { name: "Continue to check" }));

    expect(
      await screen.findByText("Step 3 of 4 · Preparing the run environment…"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Checking…" })).toBeDisabled();
    await waitFor(() => {
      expect(axiosGet).toHaveBeenCalledWith(
        "/simulate/api/harness-benchmarks/imports/imp-1/",
      );
    });

    parityPoll.resolve({ data: parityPassedE2b });

    expect(await screen.findByText("Matched")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Lock release" })).toBeEnabled();
  });

  it("handles async E2B parity job failure with error alert + Retry check button that succeeds on retry", async () => {
    const user = userEvent.setup();
    let parityAttempt = 0;

    const checkingParity1 = {
      ...IMPORT_CREATED,
      status: "checking_parity",
      parity_job_id: "job-parity-fail",
      parity_job_status: "queued",
      job_failure: null,
    };
    const failedParity = {
      ...IMPORT_CREATED,
      status: "parity_failed",
      parity_matched: false,
      parity: null,
      parity_job_id: "job-parity-fail",
      parity_job_status: "failed",
      job_failure: {
        code: "e2b_parity_error",
        message: "E2B sandbox exited with status 137",
        stage: "checking_parity",
      },
    };
    const checkingParity2 = {
      ...IMPORT_CREATED,
      status: "checking_parity",
      parity_job_id: "job-parity-ok",
      parity_job_status: "running",
      job_failure: null,
    };
    const passedParity2 = {
      ...PARITY_PASSED,
      parity_job_id: "job-parity-ok",
      parity_job_status: "completed",
      job_failure: null,
    };

    axiosGet.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/") {
        return Promise.resolve({ data: { results: CATALOG } });
      }
      if (url === "/simulate/api/harness-benchmarks/imports/imp-1/") {
        return Promise.resolve({
          data: parityAttempt === 1 ? failedParity : passedParity2,
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });
    axiosPost.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/imports/") {
        return Promise.resolve({ data: IMPORT_CREATED });
      }
      if (
        url === "/simulate/api/harness-benchmarks/imports/imp-1/parity-check/"
      ) {
        parityAttempt += 1;
        return Promise.resolve({
          data: parityAttempt === 1 ? checkingParity1 : checkingParity2,
        });
      }
      return Promise.reject(new Error(`Unexpected POST ${url}`));
    });

    renderDialog();
    await user.click(
      await screen.findByRole("radio", { name: "Select Terminal-Bench" }),
    );
    await user.click(screen.getByRole("button", { name: "Continue" }));
    await user.click(screen.getByRole("button", { name: "Continue to check" }));

    expect(
      await screen.findByText("E2B sandbox exited with status 137"),
    ).toBeInTheDocument();
    expect(
      screen.getAllByText("E2B sandbox exited with status 137"),
    ).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Lock release" })).toBeDisabled();

    const retryBtn = screen.getByRole("button", { name: "Retry check" });
    expect(retryBtn).toBeEnabled();
    await user.click(retryBtn);

    expect(await screen.findByText("Matched")).toBeInTheDocument();
    expect(screen.queryByText("E2B sandbox exited with status 137")).toBeNull();
    expect(screen.getByRole("button", { name: "Lock release" })).toBeEnabled();
    expect(parityAttempt).toBe(2);
  });

  it("polls async E2B lock release (202 locking -> Sealing locked release in E2B sandbox -> locked closes and navigates)", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const lockPoll = createDeferred();

    const lockingResponse = {
      ...PARITY_PASSED,
      status: "locking",
      lock_job_id: "job-lock-1",
      lock_job_status: "running",
      job_failure: null,
    };
    const lockedPolled = {
      ...LOCKED_RESULT,
      lock_job_id: "job-lock-1",
      lock_job_status: "completed",
      job_failure: null,
    };

    axiosGet.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/") {
        return Promise.resolve({ data: { results: CATALOG } });
      }
      if (url === "/simulate/api/harness-benchmarks/imports/imp-1/") {
        return lockPoll.promise;
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });
    axiosPost.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/imports/") {
        return Promise.resolve({ data: IMPORT_CREATED });
      }
      if (
        url === "/simulate/api/harness-benchmarks/imports/imp-1/parity-check/"
      ) {
        return Promise.resolve({ data: PARITY_PASSED });
      }
      if (url === "/simulate/api/harness-benchmarks/imports/imp-1/lock/") {
        return Promise.resolve({ data: lockingResponse });
      }
      return Promise.reject(new Error(`Unexpected POST ${url}`));
    });

    renderDialog({ onClose });
    await user.click(
      await screen.findByRole("radio", { name: "Select Terminal-Bench" }),
    );
    await user.click(screen.getByRole("button", { name: "Continue" }));
    await user.click(screen.getByRole("button", { name: "Continue to check" }));
    expect(await screen.findByText("Matched")).toBeInTheDocument();

    expect(await screen.findByText("tbench-0.2.1-sub20")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Lock release" }));

    expect(
      await screen.findByText("Step 4 of 4 · Building the environment…"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sealing…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Back" })).toBeDisabled();
    expect(screen.getByLabelText("Environment name")).toBeDisabled();
    expect(onClose).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();

    lockPoll.resolve({ data: lockedPolled });

    await waitFor(() => {
      expect(onClose).toHaveBeenCalledTimes(1);
    });
    expect(navigate).toHaveBeenCalledTimes(1);
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/env-tbench-locked-1",
    );
  });

  it("handles async E2B lock failure cleanly and allows retrying Lock release", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    let lockAttempt = 0;

    const lockingQueued = {
      ...PARITY_PASSED,
      status: "locking",
      lock_job_id: "job-lock-fail",
      lock_job_status: "queued",
      job_failure: null,
    };
    const lockFailed = {
      ...PARITY_PASSED,
      status: "parity_passed",
      lock_job_id: "job-lock-fail",
      lock_job_status: "failed",
      job_failure: {
        code: "e2b_seal_failed",
        message: "E2B sandbox failed while sealing benchmark bundle",
        stage: "locking",
      },
    };
    const lockingRetry = {
      ...PARITY_PASSED,
      status: "locking",
      lock_job_id: "job-lock-ok",
      lock_job_status: "running",
      job_failure: null,
    };
    const lockSucceeded = {
      ...LOCKED_RESULT,
      lock_job_id: "job-lock-ok",
      lock_job_status: "completed",
      job_failure: null,
    };

    axiosGet.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/") {
        return Promise.resolve({ data: { results: CATALOG } });
      }
      if (url === "/simulate/api/harness-benchmarks/imports/imp-1/") {
        return Promise.resolve({
          data: lockAttempt === 1 ? lockFailed : lockSucceeded,
        });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });
    axiosPost.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/imports/") {
        return Promise.resolve({ data: IMPORT_CREATED });
      }
      if (
        url === "/simulate/api/harness-benchmarks/imports/imp-1/parity-check/"
      ) {
        return Promise.resolve({ data: PARITY_PASSED });
      }
      if (url === "/simulate/api/harness-benchmarks/imports/imp-1/lock/") {
        lockAttempt += 1;
        return Promise.resolve({
          data: lockAttempt === 1 ? lockingQueued : lockingRetry,
        });
      }
      return Promise.reject(new Error(`Unexpected POST ${url}`));
    });

    renderDialog({ onClose });
    await user.click(
      await screen.findByRole("radio", { name: "Select Terminal-Bench" }),
    );
    await user.click(screen.getByRole("button", { name: "Continue" }));
    await user.click(screen.getByRole("button", { name: "Continue to check" }));
    expect(await screen.findByText("Matched")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Lock release" }));

    expect(
      await screen.findByText(
        "E2B sandbox failed while sealing benchmark bundle",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getAllByText("E2B sandbox failed while sealing benchmark bundle"),
    ).toHaveLength(1);
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Environment name")).toBeEnabled();

    const retryLockBtn = screen.getByRole("button", { name: "Lock release" });
    expect(retryLockBtn).toBeEnabled();
    await user.click(retryLockBtn);

    await waitFor(() => {
      expect(onClose).toHaveBeenCalledTimes(1);
    });
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/env-tbench-locked-1",
    );
    expect(lockAttempt).toBe(2);
  });

  it("stops polling on GET 500 poll error, keeps modal closable, surfaces error visibly, and recovers on Retry", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    let pollAttempt = 0;

    const checkingParity = {
      ...IMPORT_CREATED,
      status: "checking_parity",
      parity_job_id: "job-parity-500",
      parity_job_status: "running",
      job_failure: null,
    };
    const parityPassedAfterRetry = {
      ...PARITY_PASSED,
      parity_job_id: "job-parity-500",
      parity_job_status: "completed",
      job_failure: null,
    };

    axiosGet.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/") {
        return Promise.resolve({ data: { results: CATALOG } });
      }
      if (url === "/simulate/api/harness-benchmarks/imports/imp-1/") {
        pollAttempt += 1;
        if (pollAttempt === 1) {
          return Promise.reject(new Error("Status poll failed (500)"));
        }
        return Promise.resolve({ data: parityPassedAfterRetry });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });
    axiosPost.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/imports/") {
        return Promise.resolve({ data: IMPORT_CREATED });
      }
      if (
        url === "/simulate/api/harness-benchmarks/imports/imp-1/parity-check/"
      ) {
        return Promise.resolve({ data: checkingParity });
      }
      return Promise.reject(new Error(`Unexpected POST ${url}`));
    });

    renderDialog({ onClose });
    await user.click(
      await screen.findByRole("radio", { name: "Select Terminal-Bench" }),
    );
    await user.click(screen.getByRole("button", { name: "Continue" }));
    await user.click(screen.getByRole("button", { name: "Continue to check" }));

    // Poll error stops the spinner and renders visibly rather than trapping the user.
    expect(
      await screen.findByText("Status poll failed (500)"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Step 3 of 4 · Preparing the run environment…"),
    ).toBeNull();

    // The drawer stays closable after a poll failure; with an import under
    // way it asks before discarding it.
    const closeBtn = screen.getByRole("button", { name: "Close" });
    expect(closeBtn).toBeEnabled();
    await user.click(closeBtn);
    expect(onClose).toHaveBeenCalledTimes(1);

    // Clicking Retry re-polls GET /imports/<id>/ and recovers cleanly.
    const retryBtn = await screen.findByRole("button", { name: "Retry" });
    expect(retryBtn).toBeEnabled();
    await user.click(retryBtn);

    expect(await screen.findByText("Matched")).toBeInTheDocument();
    expect(screen.queryByText("Status poll failed (500)")).toBeNull();
    expect(screen.getByRole("button", { name: "Lock release" })).toBeEnabled();
    expect(pollAttempt).toBe(2);
  });

  it("completes full E2E polled parity -> polled lock flow without stale cache interference", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const parityPoll = createDeferred();
    const lockPoll = createDeferred();
    let phase = "parity";

    const checkingParity = {
      ...IMPORT_CREATED,
      status: "checking_parity",
      parity_job_id: "job-e2e-parity",
      parity_job_status: "running",
      job_failure: null,
    };
    const parityPassedE2b = {
      ...PARITY_PASSED,
      parity_job_id: "job-e2e-parity",
      parity_job_status: "completed",
      job_failure: null,
    };
    const lockingResponse = {
      ...parityPassedE2b,
      status: "locking",
      lock_job_id: "job-e2e-lock",
      lock_job_status: "running",
      job_failure: null,
    };
    const lockedPolled = {
      ...LOCKED_RESULT,
      parity_job_id: "job-e2e-parity",
      parity_job_status: "completed",
      lock_job_id: "job-e2e-lock",
      lock_job_status: "completed",
      job_failure: null,
    };

    axiosGet.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/") {
        return Promise.resolve({ data: { results: CATALOG } });
      }
      if (url === "/simulate/api/harness-benchmarks/imports/imp-1/") {
        return phase === "parity" ? parityPoll.promise : lockPoll.promise;
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });
    axiosPost.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/imports/") {
        return Promise.resolve({ data: IMPORT_CREATED });
      }
      if (
        url === "/simulate/api/harness-benchmarks/imports/imp-1/parity-check/"
      ) {
        return Promise.resolve({ data: checkingParity });
      }
      if (url === "/simulate/api/harness-benchmarks/imports/imp-1/lock/") {
        phase = "lock";
        return Promise.resolve({ data: lockingResponse });
      }
      return Promise.reject(new Error(`Unexpected POST ${url}`));
    });

    renderDialog({ onClose });
    await user.click(
      await screen.findByRole("radio", { name: "Select Terminal-Bench" }),
    );
    await user.click(screen.getByRole("button", { name: "Continue" }));
    await user.click(screen.getByRole("button", { name: "Continue to check" }));

    expect(
      await screen.findByText("Step 3 of 4 · Preparing the run environment…"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Close" })).toBeEnabled();

    parityPoll.resolve({ data: parityPassedE2b });
    expect(await screen.findByText("Matched")).toBeInTheDocument();

    expect(await screen.findByText("tbench-0.2.1-sub20")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Lock release" }));

    // Stale parity_passed cache must not overwrite the 202 locking state.
    expect(
      await screen.findByText("Step 4 of 4 · Building the environment…"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sealing…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Back" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Close" })).toBeEnabled();

    lockPoll.resolve({ data: lockedPolled });

    await waitFor(() => {
      expect(onClose).toHaveBeenCalledTimes(1);
    });
    expect(navigate).toHaveBeenCalledTimes(1);
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/env-tbench-locked-1",
    );
  });

  it("renders category filter pills for the full authentic multi-category catalog, keeps custom private benchmarks under All, and pins selected cards when hidden by filter", async () => {
    const user = userEvent.setup();
    const makeEntry = ({
      id,
      name,
      category,
      runnerKind,
      family,
      domain,
      upstream,
      graderKind,
      graderLabel,
      worldRuntime,
      sourceMode = "bundled_reference_suite",
      accessStatus = "available",
      accessLabel = "Public",
      accessNote = "",
    }) => ({
      id,
      name,
      category,
      runner_kind: runnerKind,
      family,
      domain,
      modality: "tool",
      agent_type: "tool_agent",
      description: `${name} reference suite.`,
      summary: `${name} reference suite.`,
      upstream,
      upstream_url: `https://${upstream}`,
      license: "MIT",
      source_mode: sourceMode,
      world_runtime: worldRuntime,
      default_revision: "v1.0.0",
      latest_revision: "v1.0.0",
      available_revisions: [
        {
          revision: "v1.0.0",
          label: "v1.0.0 (default)",
          release_prefix: `${id}-1.0.0`,
          released_at: "2026-11-01",
        },
      ],
      grader_kind: graderKind,
      grader_label: graderLabel,
      metric_name: "pass@1",
      default_repeats: 1,
      upstream_total_tasks: 20,
      default_splits: { train: 0, test: 20 },
      test_only: true,
      rl_allowed: false,
      rl_message: "Scores agents, never trains them.",
      access_status: accessStatus,
      access_label: accessLabel,
      access_note: accessNote,
      default_runtime_config: { max_turns: 20, timeout_seconds: 120 },
      upstream_runtime_config: { max_turns: 20, timeout_seconds: 120 },
      known_failure_task: `${id}-fail-01`,
      sample_tasks: [],
      subset_presets: [],
      determinism: "deterministic",
      deterministic_checks: [],
      llm_judged_checks: [],
      determinism_note: "",
      non_deterministic_pinning: null,
    });

    const authenticCatalog = [
      // Customer & Tool Worlds (6)
      makeEntry({
        id: "tau-bench-retail",
        name: "τ-bench · Retail",
        category: "customer_service",
        runnerKind: "stateful_tool_world",
        family: "tau-bench",
        domain: "retail",
        upstream: "github.com/sierra-research/tau-bench",
        graderKind: "tau_bench_db_hash",
        graderLabel: "τ-bench DB-hash grader",
        worldRuntime: "tau_bench_world",
      }),
      makeEntry({
        id: "tau-bench-airline",
        name: "τ-bench · Airline",
        category: "customer_service",
        runnerKind: "stateful_tool_world",
        family: "tau-bench",
        domain: "airline",
        upstream: "github.com/sierra-research/tau-bench",
        graderKind: "tau_bench_db_hash",
        graderLabel: "τ-bench DB-hash grader",
        worldRuntime: "tau_bench_world",
      }),
      makeEntry({
        id: "tau2-bench",
        name: "τ²-bench",
        category: "customer_service",
        runnerKind: "stateful_tool_world",
        family: "tau2-bench",
        domain: "telecom",
        upstream: "github.com/sierra-research/tau2-bench",
        graderKind: "tau2_dual_control",
        graderLabel: "τ²-bench dual-control grader",
        worldRuntime: "tau2_bench_world",
      }),
      makeEntry({
        id: "tau2-bench-retail",
        name: "τ²-bench · Retail",
        category: "customer_service",
        runnerKind: "stateful_tool_world",
        family: "tau2-bench",
        domain: "retail",
        upstream: "github.com/sierra-research/tau2-bench",
        graderKind: "tau2_dual_control",
        graderLabel: "τ²-bench dual-control grader",
        worldRuntime: "tau2_bench_world",
      }),
      makeEntry({
        id: "tau2-bench-airline",
        name: "τ²-bench · Airline",
        category: "customer_service",
        runnerKind: "stateful_tool_world",
        family: "tau2-bench",
        domain: "airline",
        upstream: "github.com/sierra-research/tau2-bench",
        graderKind: "tau2_dual_control",
        graderLabel: "τ²-bench dual-control grader",
        worldRuntime: "tau2_bench_world",
      }),
      makeEntry({
        id: "tau2-bench-banking-knowledge",
        name: "τ²-bench · Banking Knowledge",
        category: "customer_service",
        runnerKind: "stateful_tool_world",
        family: "tau2-bench",
        domain: "banking_knowledge",
        upstream: "github.com/sierra-research/tau2-bench",
        graderKind: "tau2_dual_control",
        graderLabel: "τ²-bench dual-control grader",
        worldRuntime: "tau2_bench_world",
      }),
      // Function Calling (5)
      makeEntry({
        id: "bfcl-v3-simple",
        name: "BFCL v3 · Simple",
        category: "function_calling",
        runnerKind: "function_calling",
        family: "bfcl",
        domain: "bfcl_simple",
        upstream: "github.com/ShishirPatil/gorilla",
        graderKind: "bfcl_ast",
        graderLabel: "BFCL AST grader",
        worldRuntime: "function_calling_world",
      }),
      makeEntry({
        id: "bfcl-v3-multiple",
        name: "BFCL v3 · Multiple",
        category: "function_calling",
        runnerKind: "function_calling",
        family: "bfcl",
        domain: "bfcl_multiple",
        upstream: "github.com/ShishirPatil/gorilla",
        graderKind: "bfcl_ast",
        graderLabel: "BFCL AST grader",
        worldRuntime: "function_calling_world",
      }),
      makeEntry({
        id: "bfcl-v3-parallel",
        name: "BFCL v3 · Parallel",
        category: "function_calling",
        runnerKind: "function_calling",
        family: "bfcl",
        domain: "bfcl_parallel",
        upstream: "github.com/ShishirPatil/gorilla",
        graderKind: "bfcl_ast",
        graderLabel: "BFCL AST grader",
        worldRuntime: "function_calling_world",
      }),
      makeEntry({
        id: "bfcl-v3-multi-turn",
        name: "BFCL v3 · Multi-Turn",
        category: "function_calling",
        runnerKind: "function_calling",
        family: "bfcl",
        domain: "bfcl_multi_turn",
        upstream: "github.com/ShishirPatil/gorilla",
        graderKind: "bfcl_multi_turn_state",
        graderLabel: "BFCL multi-turn state grader",
        worldRuntime: "function_calling_world",
      }),
      makeEntry({
        id: "toolbench-g1-g3",
        name: "ToolBench · G1–G3",
        category: "function_calling",
        runnerKind: "function_calling",
        family: "toolbench",
        domain: "toolbench",
        upstream: "github.com/OpenBMB/ToolBench",
        graderKind: "toolbench_exec",
        graderLabel: "ToolBench API execution grader",
        worldRuntime: "function_calling_world",
      }),
      // Reasoning & Math (3)
      makeEntry({
        id: "reasoning-core-symbolic",
        name: "Reasoning Core · Symbolic",
        category: "reasoning_math",
        runnerKind: "verifiable_reasoning",
        family: "reasoning-core",
        domain: "reasoning_symbolic",
        upstream: "github.com/sileod/reasoning-core",
        graderKind: "symbolic_verifier",
        graderLabel: "Symbolic verifier",
        worldRuntime: "verifiable_reasoning_world",
      }),
      makeEntry({
        id: "gsm8k",
        name: "GSM8K",
        category: "reasoning_math",
        runnerKind: "verifiable_reasoning",
        family: "gsm8k",
        domain: "gsm8k",
        upstream: "github.com/openai/grade-school-math",
        graderKind: "numeric_exact",
        graderLabel: "Canonical numeric verifier",
        worldRuntime: "verifiable_reasoning_world",
      }),
      makeEntry({
        id: "math-500",
        name: "MATH-500",
        category: "reasoning_math",
        runnerKind: "verifiable_reasoning",
        family: "math",
        domain: "math500",
        upstream: "github.com/hendrycks/math",
        graderKind: "math_symbolic",
        graderLabel: "Symbolic math verifier",
        worldRuntime: "verifiable_reasoning_world",
      }),
      // Coding & SWE (4) — note HumanEval+/MBPP+ run on verifiable_reasoning_world
      makeEntry({
        id: "humaneval-plus",
        name: "HumanEval+",
        category: "coding_swe",
        runnerKind: "verifiable_reasoning",
        family: "evalplus",
        domain: "humaneval",
        upstream: "github.com/evalplus/evalplus",
        graderKind: "code_sandbox_tests",
        graderLabel: "Isolated code test harness",
        worldRuntime: "verifiable_reasoning_world",
      }),
      makeEntry({
        id: "mbpp-plus",
        name: "MBPP+",
        category: "coding_swe",
        runnerKind: "verifiable_reasoning",
        family: "evalplus",
        domain: "mbpp",
        upstream: "github.com/evalplus/evalplus",
        graderKind: "code_sandbox_tests",
        graderLabel: "Isolated code test harness",
        worldRuntime: "verifiable_reasoning_world",
      }),
      makeEntry({
        id: "swe-bench-verified",
        name: "SWE-bench Verified",
        category: "coding_swe",
        runnerKind: "repo_patch_swe",
        family: "swe-bench",
        domain: "swe_verified",
        upstream: "github.com/SWE-bench/SWE-bench",
        graderKind: "swe_repo_patch_tests",
        graderLabel: "SWE FAIL_TO_PASS / PASS_TO_PASS",
        worldRuntime: "swe_repo_patch_world",
      }),
      makeEntry({
        id: "swe-rebench-v2",
        name: "SWE-rebench v2",
        category: "coding_swe",
        runnerKind: "repo_patch_swe",
        family: "swe-bench",
        domain: "swe_rebench",
        upstream: "github.com/SWE-rebench/SWE-bench-fork",
        graderKind: "swe_repo_patch_tests",
        graderLabel: "SWE FAIL_TO_PASS / PASS_TO_PASS",
        worldRuntime: "swe_repo_patch_world",
      }),
      // Terminal & CLI (4)
      makeEntry({
        id: "terminal-bench",
        name: "Terminal-Bench",
        category: "terminal_cli",
        runnerKind: "container_shell",
        family: "terminal-bench",
        domain: "terminal",
        upstream: "github.com/laude-institute/terminal-bench",
        graderKind: "terminal_bench_container_tests",
        graderLabel: "Terminal-Bench container test grader",
        worldRuntime: "container_shell_world",
      }),
      makeEntry({
        id: "terminal-bench-2",
        name: "Terminal-Bench 2.0",
        category: "terminal_cli",
        runnerKind: "container_shell",
        family: "terminal-bench",
        domain: "tb2",
        upstream: "github.com/harbor-framework/terminal-bench-2",
        graderKind: "terminal_bench_container_tests",
        graderLabel: "Terminal test suite",
        worldRuntime: "container_shell_world",
      }),
      makeEntry({
        id: "endless-terminals",
        name: "Endless Terminals",
        category: "terminal_cli",
        runnerKind: "container_shell",
        family: "endless-terminals",
        domain: "endless",
        upstream: "github.com/kanishkg/endless-terminals",
        graderKind: "terminal_bench_container_tests",
        graderLabel: "Terminal test suite",
        worldRuntime: "container_shell_world",
      }),
      makeEntry({
        id: "ctf-security-bench",
        name: "CTF Security Bench",
        category: "terminal_cli",
        runnerKind: "container_shell",
        family: "ctf-security",
        domain: "ctf",
        upstream: "github.com/future-agi/ctf-security-bench",
        graderKind: "ctf_flag_verifier",
        graderLabel: "CTF flag verifier",
        worldRuntime: "container_shell_world",
      }),
      // Private custom listing (category: "custom" stays under All only)
      makeEntry({
        id: "org-private-custom",
        name: "Org Private Custom Bench",
        category: "custom",
        runnerKind: "custom_private",
        family: "private",
        domain: "org_private",
        upstream: "github.com/customer-org/private-evals",
        graderKind: "custom_private",
        graderLabel: "Private repository grader",
        worldRuntime: null,
        accessStatus: "needs_access",
        accessLabel: "Listed · Needs access",
        accessNote: "Request repository access from your workspace admin.",
      }),
    ];

    axiosGet.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/") {
        return Promise.resolve({ data: { results: authenticCatalog } });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    renderDialog();

    expect(await screen.findByText("SWE-bench Verified")).toBeInTheDocument();
    expect(screen.getAllByRole("radio")).toHaveLength(23);
    expect(screen.getByRole("status")).toHaveTextContent("23 benchmarks shown");

    // Private category: "custom" entry appears under All without adding to domain categories.
    expect(screen.getByText("Org Private Custom Bench")).toBeInTheDocument();
    const allPill = screen.getByRole("button", { name: "All (23)" });
    const customerPill = screen.getByRole("button", {
      name: "Customer & Tool Worlds (6)",
    });
    const fnPill = screen.getByRole("button", {
      name: "Function Calling (5)",
    });
    const swePill = screen.getByRole("button", { name: "Coding & SWE (4)" });
    const cliPill = screen.getByRole("button", {
      name: "Terminal & CLI (4)",
    });
    const mathPill = screen.getByRole("button", {
      name: "Reasoning & Math (3)",
    });
    expect(allPill).toHaveAttribute("aria-pressed", "true");

    // Function Calling (5)
    await user.click(fnPill);
    expect(fnPill).toHaveAttribute("aria-pressed", "true");
    expect(screen.getAllByRole("radio")).toHaveLength(5);
    expect(screen.getByText("BFCL v3 · Simple")).toBeInTheDocument();
    expect(screen.getAllByText(/BFCL AST grader/)).toHaveLength(3);
    expect(
      screen.getByText(/BFCL multi-turn state grader/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/ToolBench API execution grader/),
    ).toBeInTheDocument();
    expect(screen.queryByText("SWE-bench Verified")).toBeNull();

    // Coding & SWE (4) — includes HumanEval+, MBPP+, SWE-bench Verified, SWE-rebench v2
    await user.click(swePill);
    expect(screen.getAllByRole("radio")).toHaveLength(4);
    expect(screen.getByText("HumanEval+")).toBeInTheDocument();
    expect(screen.getByText("SWE-bench Verified")).toBeInTheDocument();
    expect(screen.getAllByText(/Isolated code test harness/)).toHaveLength(2);
    expect(
      screen.getAllByText(/SWE FAIL_TO_PASS \/ PASS_TO_PASS/),
    ).toHaveLength(2);

    // Terminal & CLI (4)
    await user.click(cliPill);
    expect(screen.getAllByRole("radio")).toHaveLength(4);
    expect(screen.getByText("Terminal-Bench 2.0")).toBeInTheDocument();
    expect(screen.getByText("Endless Terminals")).toBeInTheDocument();
    expect(screen.getByText("CTF Security Bench")).toBeInTheDocument();
    expect(screen.getByText(/CTF flag verifier/)).toBeInTheDocument();

    // Reasoning & Math (3)
    await user.click(mathPill);
    expect(screen.getAllByRole("radio")).toHaveLength(3);
    expect(screen.getByText("Reasoning Core · Symbolic")).toBeInTheDocument();
    expect(screen.getByText("GSM8K")).toBeInTheDocument();
    expect(screen.getByText("MATH-500")).toBeInTheDocument();
    expect(screen.getByText(/Symbolic verifier/)).toBeInTheDocument();
    expect(screen.getByText(/Canonical numeric verifier/)).toBeInTheDocument();
    expect(screen.getByText(/Symbolic math verifier/)).toBeInTheDocument();

    // Customer & Tool Worlds (6)
    await user.click(customerPill);
    expect(screen.getAllByRole("radio")).toHaveLength(6);
    expect(screen.getByText("τ-bench · Retail")).toBeInTheDocument();
    expect(
      screen.getByText("τ²-bench · Banking Knowledge"),
    ).toBeInTheDocument();

    // Back to All (23)
    await user.click(allPill);
    expect(screen.getAllByRole("radio")).toHaveLength(23);

    // P1-1: Select SWE-bench Verified, then switch category so it is hidden by filter ->
    // pinned selected card remains visible with "Selected · hidden by filter" and Continue stays enabled.
    await user.click(
      screen.getByRole("radio", { name: "Select SWE-bench Verified" }),
    );
    expect(screen.getByRole("button", { name: "Continue" })).toBeEnabled();

    await user.click(fnPill);
    expect(screen.getByText("SWE-bench Verified")).toBeInTheDocument();
    expect(screen.getByText("Selected · hidden by filter")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(
      "5 benchmarks matched · 1 selected shown",
    );
    expect(
      screen.getByRole("radio", { name: "Select SWE-bench Verified" }),
    ).toBeChecked();
    expect(screen.getAllByRole("radio")).toHaveLength(6); // 1 pinned + 5 function calling
    expect(screen.getByRole("button", { name: "Continue" })).toBeEnabled();

    // Even under an empty-search state, the pinned selected card stays visible above the empty notice.
    const searchInput = screen.getByLabelText("Search benchmarks");
    await user.type(searchInput, "no-such-benchmark-xyz");
    expect(
      screen.getByText("No benchmarks match your current filter."),
    ).toBeInTheDocument();
    expect(screen.getByText("Selected · hidden by filter")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(
      "0 benchmarks matched · 1 selected shown",
    );
    expect(
      screen.getByRole("radio", { name: "Select SWE-bench Verified" }),
    ).toBeChecked();
    expect(screen.getByRole("button", { name: "Continue" })).toBeEnabled();
  });

  it("filters via instant search (name, category label, grader, upstream), updates pill counts, keeps needs_access disabled, handles Escape & focus retention, and hides zero-count pills on small catalogs", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();

    // Small 3-entry CATALOG: only Customer & Tool Worlds (1) and Terminal & CLI (1) appear (plus All (3)).
    renderDialog({ onClose });
    expect(await screen.findByText("Terminal-Bench")).toBeInTheDocument();

    expect(screen.getByRole("button", { name: "All (3)" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Customer & Tool Worlds (1)" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Terminal & CLI (1)" }),
    ).toBeInTheDocument();
    // Zero-count category pills are hidden on small catalogs.
    expect(
      screen.queryByRole("button", { name: /^Function Calling/ }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: /^Coding & SWE/ })).toBeNull();
    expect(
      screen.queryByRole("button", { name: /^Reasoning & Math/ }),
    ).toBeNull();

    const searchInput = screen.getByLabelText("Search benchmarks");

    // Search matching private needs_access entry keeps it disabled & unselectable.
    await user.type(searchInput, "Org Private");
    expect(screen.getByRole("button", { name: "All (1)" })).toBeInTheDocument();
    const privateRadio = screen.getByRole("radio", {
      name: "Select Org Private Evaluation Suite",
    });
    expect(privateRadio).toBeDisabled();
    expect(screen.getByRole("button", { name: "Continue" })).toBeDisabled();

    // Escape clears search without closing the dialog!
    await user.keyboard("{Escape}");
    expect(searchInput).toHaveValue("");
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getAllByRole("radio")).toHaveLength(3);

    // Search by category label ("worlds" -> "Customer & Tool Worlds") updates post-search pill counts and live region.
    await user.type(searchInput, "worlds");
    expect(screen.getAllByRole("radio")).toHaveLength(1);
    expect(screen.getByText("τ²-bench")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("1 benchmark shown");
    expect(
      screen.getByRole("button", { name: "Customer & Tool Worlds (1)" }),
    ).toBeInTheDocument();

    // Clear search button clears query AND retains focus on search input.
    await user.click(screen.getByRole("button", { name: "Clear search" }));
    expect(searchInput).toHaveValue("");
    expect(searchInput).toHaveFocus();
    expect(screen.getAllByRole("radio")).toHaveLength(3);

    // Search by grader label and upstream repo.
    await user.type(searchInput, "τ²-bench hybrid grader");
    expect(screen.getAllByRole("radio")).toHaveLength(1);
    expect(screen.getByText("τ²-bench")).toBeInTheDocument();

    await user.clear(searchInput);
    await user.type(searchInput, "laude-institute/terminal-bench");
    expect(screen.getAllByRole("radio")).toHaveLength(1);
    expect(screen.getByText("Terminal-Bench")).toBeInTheDocument();

    // Empty-search state + Clear filters restores full list.
    await user.clear(searchInput);
    await user.type(searchInput, "no-such-benchmark-xyz");
    expect(
      screen.getByText("No benchmarks match your current filter."),
    ).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("0 benchmarks shown");
    expect(screen.queryAllByRole("radio")).toHaveLength(0);

    await user.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(screen.getAllByRole("radio")).toHaveLength(3);
    expect(searchInput).toHaveValue("");
  });

  it("resumes an existing import via initialImportId directly at Step 3 (Check and lock) without resetting", async () => {
    axiosGet.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/") {
        return Promise.resolve({ data: { results: CATALOG } });
      }
      if (url === "/simulate/api/harness-benchmarks/imports/imp-1/") {
        return Promise.resolve({ data: PARITY_PASSED });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    renderDialog({
      initialBenchmarkId: "terminal-bench",
      initialImportId: "imp-1",
    });

    expect(await screen.findByText("Matched")).toBeInTheDocument();
    expect(
      screen.getByRole("region", { name: "Lock as a release" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Lock release" })).toBeEnabled();
    expect(axiosPost).not.toHaveBeenCalled();
  });

  it("resumes a configured import via initialImportId at Step 2 (Version and tasks)", async () => {
    axiosGet.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/") {
        return Promise.resolve({ data: { results: CATALOG } });
      }
      if (url === "/simulate/api/harness-benchmarks/imports/imp-1/") {
        return Promise.resolve({ data: IMPORT_CREATED });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    renderDialog({
      initialBenchmarkId: "terminal-bench",
      initialImportId: "imp-1",
    });

    expect(
      await screen.findByRole("button", { name: "Continue to check" }),
    ).toBeInTheDocument();
    expect(axiosPost).not.toHaveBeenCalled();
  });

  it("closes cleanly with background progress toast while parity check is running without discarding", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const checkingImport = {
      ...IMPORT_CREATED,
      status: "checking_parity",
      parity_job_id: "job-parity-1",
      parity_job_status: "running",
    };

    axiosGet.mockImplementation((url) => {
      if (url === "/simulate/api/harness-benchmarks/") {
        return Promise.resolve({ data: { results: CATALOG } });
      }
      if (url === "/simulate/api/harness-benchmarks/imports/imp-1/") {
        return Promise.resolve({ data: checkingImport });
      }
      return Promise.reject(new Error(`Unexpected GET ${url}`));
    });

    renderDialog({
      onClose,
      initialBenchmarkId: "terminal-bench",
      initialImportId: "imp-1",
    });

    expect(await screen.findByText(/Checking…/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Discard this import?")).toBeNull();
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Still importing in the background. We'll show it here when it's ready.",
      { variant: "info" },
    );
  });
});
