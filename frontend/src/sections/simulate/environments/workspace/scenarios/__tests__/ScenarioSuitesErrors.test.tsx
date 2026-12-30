import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import type { NamedSuite } from "src/api/simulate-environments/namedSuites";
import type { ScenarioSuites } from "../step/useScenarioSuites";

const mockEnqueueSnackbar = vi.fn();
const mockCloseSnackbar = vi.fn();
const mockDeleteMutate = vi.fn();

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal<typeof import("notistack")>();
  return {
    ...actual,
    useSnackbar: () => ({
      enqueueSnackbar: mockEnqueueSnackbar,
      closeSnackbar: mockCloseSnackbar,
    }),
  };
});

vi.mock("src/api/simulate-environments/namedSuites", async (importOriginal) => {
  const actual =
    await importOriginal<
      typeof import("src/api/simulate-environments/namedSuites")
    >();
  return {
    ...actual,
    useDeleteNamedSuite: () => ({
      mutate: mockDeleteMutate,
      isPending: false,
    }),
  };
});

vi.mock("src/api/simulate-environments/scenarioTags", () => ({
  useEnvironmentTags: () => ({ data: [] }),
  useChangeScenarioTags: () => ({ mutate: vi.fn(), isPending: false }),
}));

import ScenarioSuitesManager from "../step/ScenarioSuitesManager";
import ScenarioSuitesBar from "../step/ScenarioSuitesBar";

const EXISTING_SUITE: NamedSuite = {
  id: "suite-1",
  name: "Smoke",
  description: "",
  version: 1,
  scenario_keys: ["scn-1"],
  revs: {},
  updated_at: "2026-12-03T10:00:00Z",
};

const CONFLICT_MESSAGE =
  "A suite named 'Smoke' already exists in this environment";

const CONFLICT_409 = {
  error: "named_suite_already_exists",
  message: CONFLICT_MESSAGE,
  retryable: false,
  statusCode: 409,
};

function makeSuites(
  overrides: {
    createMutateAsync?: ReturnType<typeof vi.fn>;
    updateMutateAsync?: ReturnType<typeof vi.fn>;
    updateMutate?: ReturnType<typeof vi.fn>;
  } = {},
): ScenarioSuites {
  return {
    namedSuites: [EXISTING_SUITE],
    loading: false,
    createNamedSuite: {
      mutateAsync: overrides.createMutateAsync ?? vi.fn(),
      mutate: vi.fn(),
      isPending: false,
    },
    updateNamedSuite: {
      mutateAsync: overrides.updateMutateAsync ?? vi.fn(),
      mutate: overrides.updateMutate ?? vi.fn(),
      isPending: false,
    },
  } as unknown as ScenarioSuites;
}

describe("ScenarioSuitesManager and ScenarioSuitesBar 409 error handling", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders backend 409 duplicate suite message inline in TagsAndSuitesDrawer instead of generic snackbar", async () => {
    const user = userEvent.setup();
    const createMutateAsync = vi.fn().mockRejectedValueOnce(CONFLICT_409);

    render(
      <ScenarioSuitesManager
        envId="env-1"
        open
        onClose={vi.fn()}
        suites={makeSuites({ createMutateAsync })}
        hasStates={false}
        readOnly={false}
        onShowSuite={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: "New suite" }));
    const input = screen.getByPlaceholderText("New suite name");
    fireEvent.change(input, { target: { value: "Smoke" } });
    await user.click(screen.getByRole("button", { name: "Create suite" }));

    expect(await screen.findByText(CONFLICT_MESSAGE)).toBeInTheDocument();
    expect(input).toHaveValue("Smoke");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(mockEnqueueSnackbar).not.toHaveBeenCalled();
  });

  it("surfaces the real server error in snackbar fallback if the drawer closes before a failing create settles", async () => {
    const user = userEvent.setup();
    let rejectCreate: (err: unknown) => void = () => {};
    const createMutateAsync = vi.fn().mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          rejectCreate = reject;
        }),
    );
    const suites = makeSuites({ createMutateAsync });

    const { rerender } = render(
      <ScenarioSuitesManager
        envId="env-1"
        open
        onClose={vi.fn()}
        suites={suites}
        hasStates={false}
        readOnly={false}
        onShowSuite={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: "New suite" }));
    fireEvent.change(screen.getByPlaceholderText("New suite name"), {
      target: { value: "Smoke" },
    });
    await user.click(screen.getByRole("button", { name: "Create suite" }));

    rerender(
      <ScenarioSuitesManager
        envId="env-1"
        open={false}
        onClose={vi.fn()}
        suites={suites}
        hasStates={false}
        readOnly={false}
        onShowSuite={vi.fn()}
      />,
    );

    rejectCreate(CONFLICT_409);

    await waitFor(() =>
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith(CONFLICT_MESSAGE, {
        variant: "error",
      }),
    );
  });

  it("renders backend 409 duplicate suite message inline in GroupsBar popover and keeps it open", async () => {
    const user = userEvent.setup();
    const createMutateAsync = vi.fn().mockRejectedValueOnce(CONFLICT_409);

    render(
      <ScenarioSuitesBar
        envId="env-1"
        suites={makeSuites({ createMutateAsync })}
        filter={{
          query: "",
          listFilters: {},
          hasSearchOrFilters: false,
          activeSuiteId: null,
          handleSelectSuite: vi.fn(),
        } as never}
        sel={{ count: 0, clear: vi.fn() } as never}
        resolveSelection={vi.fn()}
        totalCount={5}
        matchCount={5}
        readOnly={false}
        trials={1}
      />,
    );

    await user.click(screen.getByRole("button", { name: "New suite" }));
    const input = screen.getByPlaceholderText("Refund release gate");
    await user.type(input, "Smoke");
    await user.click(screen.getByRole("button", { name: "Create suite" }));

    expect(await screen.findByText(CONFLICT_MESSAGE)).toBeInTheDocument();
    expect(input).toHaveValue("Smoke");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(mockEnqueueSnackbar).not.toHaveBeenCalled();
  });
});
