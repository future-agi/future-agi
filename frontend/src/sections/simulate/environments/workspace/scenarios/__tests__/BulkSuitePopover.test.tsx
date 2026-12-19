import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";

import type { NamedSuite } from "src/api/simulate-environments/namedSuites";

const mockEnqueueSnackbar = vi.fn();
const mockCloseSnackbar = vi.fn();
const mockCreateMutate = vi.fn();
const mockUpdateMutate = vi.fn();
const mockUpdateMutateAsync = vi.fn();
const mockDeleteMutateAsync = vi.fn();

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
    useCreateNamedSuite: () => ({
      mutate: mockCreateMutate,
      isPending: false,
    }),
    useUpdateNamedSuite: () => ({
      mutate: mockUpdateMutate,
      mutateAsync: mockUpdateMutateAsync,
      isPending: false,
    }),
    useDeleteNamedSuite: () => ({
      mutateAsync: mockDeleteMutateAsync,
      isPending: false,
    }),
  };
});

import BulkSuitePopover from "../BulkSuitePopover";

const EXISTING_SUITE: NamedSuite = {
  id: "suite-existing",
  name: "Smoke",
  description: "",
  version: 2,
  scenario_keys: ["scn-1"],
  revs: {},
  updated_at: "2026-12-03T10:00:00Z",
};

function renderModal(ui: ReactNode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
}

describe("BulkSuitePopover", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders centered ClosableDialog with autocomplete, gated Copy as command with quoted keys, Cancel, and Add to suite · N", async () => {
    const user = userEvent.setup();
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    const onClose = vi.fn();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    renderModal(
      <BulkSuitePopover
        envId="env-42"
        anchorEl={anchorEl}
        suites={[EXISTING_SUITE]}
        count={2}
        resolveKeys={async () => ["scn-1", "scn 2"]}
        onClose={onClose}
      />,
    );

    expect(
      screen.getByRole("dialog", { name: "Add 2 scenarios to a suite" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "The same scenarios, not copies. They stay in any other suite too.",
      ),
    ).toBeInTheDocument();

    const submitButton = screen.getByRole("button", {
      name: "Add to suite · 2",
    });
    const copyButton = screen.getByRole("button", {
      name: "Copy as command",
    });
    expect(submitButton).toBeDisabled();
    expect(copyButton).toBeDisabled();

    const input = screen.getByPlaceholderText("Refund release gate");
    fireEvent.change(input, { target: { value: "Bob's $100 `gate`" } });

    expect(submitButton).toBeEnabled();
    expect(copyButton).toBeEnabled();

    await user.click(copyButton);
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith(
        "fi sim scenarios suite add 'Bob'\\''s $100 `gate`' --env 'env-42' 'scn-1' 'scn 2'",
      ),
    );
    expect(screen.getByRole("button", { name: "Copied" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    anchorEl.remove();
  });

  it("lets Enter select a highlighted Autocomplete option instead of creating a suite with the partial prefix", async () => {
    const user = userEvent.setup();
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);

    renderModal(
      <BulkSuitePopover
        envId="env-42"
        anchorEl={anchorEl}
        suites={[EXISTING_SUITE]}
        count={2}
        resolveKeys={async () => ["scn-1", "scn-2"]}
        onClose={vi.fn()}
      />,
    );

    const input = screen.getByPlaceholderText("Refund release gate");
    // The existing suites show as soon as the dialog opens, before any typing.
    expect(
      await screen.findByRole("option", { name: "Smoke" }),
    ).toBeInTheDocument();
    await user.type(input, "Sm");
    await user.keyboard("{ArrowDown}{Enter}");

    expect(input).toHaveValue("Smoke");
    expect(mockCreateMutate).not.toHaveBeenCalled();
    expect(mockUpdateMutate).not.toHaveBeenCalled();

    await user.keyboard("{Enter}");
    await waitFor(() => expect(mockUpdateMutate).toHaveBeenCalledTimes(1));
    expect(mockUpdateMutate.mock.calls[0][0]).toEqual({
      suiteId: "suite-existing",
      add_keys: ["scn-1", "scn-2"],
    });
    anchorEl.remove();
  });

  it("disables submit while suites are loading and shows an info toast when no saved keys resolve", async () => {
    const user = userEvent.setup();
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);

    const { rerender } = renderModal(
      <BulkSuitePopover
        envId="env-42"
        anchorEl={anchorEl}
        suites={[]}
        loading
        count={2}
        resolveKeys={async () => []}
        onClose={vi.fn()}
      />,
    );

    const input = screen.getByPlaceholderText("Refund release gate");
    fireEvent.change(input, { target: { value: "Smoke" } });
    expect(
      screen.getByRole("button", { name: "Add to suite · 2" }),
    ).toBeDisabled();

    rerender(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <BulkSuitePopover
          envId="env-42"
          anchorEl={anchorEl}
          suites={[]}
          loading={false}
          count={2}
          resolveKeys={async () => []}
          onClose={vi.fn()}
        />
      </QueryClientProvider>,
    );

    await user.click(screen.getByRole("button", { name: "Add to suite · 2" }));
    await waitFor(() =>
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
        "No saved scenarios to add to a suite.",
        { variant: "info" },
      ),
    );
    expect(mockCreateMutate).not.toHaveBeenCalled();
    expect(mockUpdateMutate).not.toHaveBeenCalled();
    anchorEl.remove();
  });

  it("does not copy or mark Copied when navigator.clipboard is unavailable or resolveKeys rejects", async () => {
    const user = userEvent.setup();
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    Object.defineProperty(navigator, "clipboard", {
      value: undefined,
      configurable: true,
    });

    const { unmount } = renderModal(
      <BulkSuitePopover
        envId="env-42"
        anchorEl={anchorEl}
        suites={[]}
        count={1}
        resolveKeys={async () => ["scn-1"]}
        onClose={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByPlaceholderText("Refund release gate"), {
      target: { value: "Smoke gate" },
    });
    await user.click(screen.getByRole("button", { name: "Copy as command" }));
    expect(
      screen.queryByRole("button", { name: "Copied" }),
    ).not.toBeInTheDocument();

    unmount();

    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    renderModal(
      <BulkSuitePopover
        envId="env-42"
        anchorEl={anchorEl}
        suites={[]}
        count={1}
        resolveKeys={async () => {
          throw new Error("Network error");
        }}
        onClose={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByPlaceholderText("Refund release gate"), {
      target: { value: "Smoke gate" },
    });
    await user.click(screen.getByRole("button", { name: "Copy as command" }));
    expect(writeText).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("button", { name: "Copied" }),
    ).not.toBeInTheDocument();

    anchorEl.remove();
  });

  it("creates a new suite with Undo and View suite actions on the toast", async () => {
    const user = userEvent.setup();
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    const onSelectSuite = vi.fn();
    mockDeleteMutateAsync.mockResolvedValue(undefined);
    mockCreateMutate.mockImplementation(
      (
        payload: { name: string; scenario_keys: string[] },
        options?: { onSuccess?: (created: NamedSuite) => void },
      ) => {
        options?.onSuccess?.({
          id: "suite-new-1",
          name: payload.name,
          description: "",
          version: 1,
          scenario_keys: payload.scenario_keys,
          revs: {},
          updated_at: "2026-12-03T11:00:00Z",
        });
      },
    );

    renderModal(
      <BulkSuitePopover
        envId="env-42"
        anchorEl={anchorEl}
        suites={[]}
        count={2}
        resolveKeys={async () => ["scn-1", "scn-2"]}
        onClose={vi.fn()}
        onSelectSuite={onSelectSuite}
      />,
    );

    fireEvent.change(screen.getByPlaceholderText("Refund release gate"), {
      target: { value: "Refund release gate" },
    });
    await user.click(screen.getByRole("button", { name: "Add to suite · 2" }));

    await waitFor(() => expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1));
    const [message, snackbarOptions] = mockEnqueueSnackbar.mock.calls[0] as [
      string,
      { action: (key: string) => ReactNode },
    ];
    expect(message).toBe("2 scenarios added to Refund release gate.");

    const { unmount } = renderModal(snackbarOptions.action("toast-1"));
    await user.click(screen.getByRole("button", { name: "Undo" }));
    expect(mockCloseSnackbar).toHaveBeenCalledWith("toast-1");
    expect(mockDeleteMutateAsync).toHaveBeenCalledWith({
      suiteId: "suite-new-1",
    });

    unmount();
    renderModal(snackbarOptions.action("toast-2"));
    await user.click(screen.getByRole("button", { name: "View suite" }));
    expect(mockCloseSnackbar).toHaveBeenCalledWith("toast-2");
    expect(onSelectSuite).toHaveBeenCalledWith("suite-new-1");

    anchorEl.remove();
  });

  it("adds to an existing suite and undoes only newly added keys", async () => {
    const user = userEvent.setup();
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    mockUpdateMutateAsync.mockResolvedValue(undefined);
    mockUpdateMutate.mockImplementation(
      (
        _payload: { suiteId: string; add_keys: string[] },
        options?: { onSuccess?: () => void },
      ) => {
        options?.onSuccess?.();
      },
    );

    renderModal(
      <BulkSuitePopover
        envId="env-42"
        anchorEl={anchorEl}
        suites={[EXISTING_SUITE]}
        count={2}
        resolveKeys={async () => ["scn-1", "scn-2"]}
        onClose={vi.fn()}
        onSelectSuite={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByPlaceholderText("Refund release gate"), {
      target: { value: "Smoke" },
    });
    await user.click(screen.getByRole("button", { name: "Add to suite · 2" }));

    await waitFor(() => expect(mockUpdateMutate).toHaveBeenCalledTimes(1));
    expect(mockUpdateMutate.mock.calls[0][0]).toEqual({
      suiteId: "suite-existing",
      add_keys: ["scn-1", "scn-2"],
    });

    const [message, snackbarOptions] = mockEnqueueSnackbar.mock.calls[0] as [
      string,
      { action: (key: string) => ReactNode },
    ];
    expect(message).toBe("1 scenario added to Smoke.");

    renderModal(snackbarOptions.action("toast-3"));
    await user.click(screen.getByRole("button", { name: "Undo" }));
    expect(mockUpdateMutateAsync).toHaveBeenCalledWith({
      suiteId: "suite-existing",
      remove_keys: ["scn-2"],
    });

    anchorEl.remove();
  });

  it("creates a distinct suite when the typed name differs only by case from an existing suite", async () => {
    const user = userEvent.setup();
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    mockCreateMutate.mockImplementation(
      (
        payload: { name: string; scenario_keys: string[] },
        options?: { onSuccess?: (created: NamedSuite) => void },
      ) => {
        options?.onSuccess?.({
          id: "suite-lowercase",
          name: payload.name,
          description: "",
          version: 1,
          scenario_keys: payload.scenario_keys,
          revs: {},
          updated_at: "2026-12-03T12:00:00Z",
        });
      },
    );

    renderModal(
      <BulkSuitePopover
        envId="env-42"
        anchorEl={anchorEl}
        suites={[EXISTING_SUITE]}
        count={2}
        resolveKeys={async () => ["scn-1", "scn-2"]}
        onClose={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByPlaceholderText("Refund release gate"), {
      target: { value: "smoke" },
    });
    await user.click(screen.getByRole("button", { name: "Add to suite · 2" }));

    await waitFor(() => expect(mockCreateMutate).toHaveBeenCalledTimes(1));
    expect(mockUpdateMutate).not.toHaveBeenCalled();
    expect(mockCreateMutate.mock.calls[0][0]).toEqual({
      name: "smoke",
      scenario_keys: ["scn-1", "scn-2"],
    });
    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      "2 scenarios added to smoke.",
      expect.objectContaining({ variant: "success" }),
    );

    anchorEl.remove();
  });

  it("reports only newly added scenarios when some selected scenarios are already in the suite", async () => {
    const user = userEvent.setup();
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    mockUpdateMutateAsync.mockResolvedValue(undefined);
    mockUpdateMutate.mockImplementation(
      (
        _payload: { suiteId: string; add_keys: string[] },
        options?: { onSuccess?: () => void },
      ) => {
        options?.onSuccess?.();
      },
    );

    const suiteWithThree: NamedSuite = {
      ...EXISTING_SUITE,
      scenario_keys: ["scn-1", "scn-2", "scn-3"],
    };

    renderModal(
      <BulkSuitePopover
        envId="env-42"
        anchorEl={anchorEl}
        suites={[suiteWithThree]}
        count={5}
        resolveKeys={async () => ["scn-1", "scn-2", "scn-3", "scn-4", "scn-5"]}
        onClose={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByPlaceholderText("Refund release gate"), {
      target: { value: "Smoke" },
    });
    await user.click(screen.getByRole("button", { name: "Add to suite · 5" }));

    await waitFor(() => expect(mockUpdateMutate).toHaveBeenCalledTimes(1));
    expect(mockUpdateMutate.mock.calls[0][0]).toEqual({
      suiteId: "suite-existing",
      add_keys: ["scn-1", "scn-2", "scn-3", "scn-4", "scn-5"],
    });

    const [message, snackbarOptions] = mockEnqueueSnackbar.mock.calls[0] as [
      string,
      { action: (key: string) => ReactNode },
    ];
    expect(message).toBe("2 scenarios added to Smoke.");

    renderModal(snackbarOptions.action("toast-partial"));
    await user.click(screen.getByRole("button", { name: "Undo" }));
    expect(mockUpdateMutateAsync).toHaveBeenCalledWith({
      suiteId: "suite-existing",
      remove_keys: ["scn-4", "scn-5"],
    });

    anchorEl.remove();
  });

  it("shows an already-in-suite notice without mutating when all selected scenarios are already in the suite", async () => {
    const user = userEvent.setup();
    const anchorEl = document.createElement("button");
    document.body.appendChild(anchorEl);
    const onClose = vi.fn();
    const onDone = vi.fn();
    const onSelectSuite = vi.fn();

    const suiteWithAll: NamedSuite = {
      ...EXISTING_SUITE,
      scenario_keys: ["scn-1", "scn-2"],
    };

    renderModal(
      <BulkSuitePopover
        envId="env-42"
        anchorEl={anchorEl}
        suites={[suiteWithAll]}
        count={2}
        resolveKeys={async () => ["scn-1", "scn-2"]}
        onClose={onClose}
        onDone={onDone}
        onSelectSuite={onSelectSuite}
      />,
    );

    fireEvent.change(screen.getByPlaceholderText("Refund release gate"), {
      target: { value: "Smoke" },
    });
    await user.click(screen.getByRole("button", { name: "Add to suite · 2" }));

    await waitFor(() => expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1));
    expect(mockUpdateMutate).not.toHaveBeenCalled();
    expect(mockCreateMutate).not.toHaveBeenCalled();

    const [message, snackbarOptions] = mockEnqueueSnackbar.mock.calls[0] as [
      string,
      { variant: string; action: (key: string) => ReactNode },
    ];
    expect(message).toBe("All selected scenarios are already in Smoke.");
    expect(snackbarOptions.variant).toBe("info");
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onDone).toHaveBeenCalledTimes(1);

    renderModal(snackbarOptions.action("toast-already"));
    await user.click(screen.getByRole("button", { name: "View suite" }));
    expect(mockCloseSnackbar).toHaveBeenCalledWith("toast-already");
    expect(onSelectSuite).toHaveBeenCalledWith("suite-existing");

    anchorEl.remove();
  });
});
