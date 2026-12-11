/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import TestPlayground from "../TestPlayground";

const mocks = vi.hoisted(() => ({
  setDefault: vi.fn(),
  notify: vi.fn(),
}));

// Two saved versions: V2 is the default, V1 is older.
const versions = [
  { id: "version-2", version_number: 2, is_default: true },
  { id: "version-1", version_number: 1, is_default: false },
];

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("../../hooks/useEvalVersions", () => ({
  useEvalVersions: () => ({ data: { versions } }),
  useSetDefaultVersion: () => ({ mutateAsync: mocks.setDefault }),
}));
vi.mock("notistack", async (original) => ({
  ...(await original()),
  useSnackbar: () => ({ enqueueSnackbar: mocks.notify }),
}));
vi.mock("../../hooks/useCompositeEval", () => ({
  useExecuteCompositeEval: () => ({}),
  useExecuteCompositeEvalAdhoc: () => ({}),
}));
vi.mock("../../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({ state: {}, start: vi.fn() }),
}));
vi.mock("src/hooks/use-credit-exhaustion", () => ({
  useCreditExhaustion: () => ({ handleError: vi.fn() }),
}));
vi.mock("../CodeEditor", () => ({ default: () => null }));
vi.mock("../EvalResultDisplay", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../DatasetTestMode", async () => ({
  default: (await import("react")).forwardRef(function DatasetPreview() {
    return null;
  }),
}));
vi.mock("../TracingTestMode", async () => ({
  default: (await import("react")).forwardRef(function TracingPreview() {
    return null;
  }),
}));
vi.mock("../SimulationTestMode", async () => ({
  default: (await import("react")).forwardRef(function SimulationPreview() {
    return null;
  }),
}));

beforeEach(() => {
  vi.clearAllMocks();
  mocks.setDefault.mockResolvedValue({
    id: "version-1",
    version_number: 1,
    is_default: true,
  });
});

async function openOlderVersionMenu({
  isComposite,
  unsavedChanges = false,
  onVersionSelect = vi.fn(),
}) {
  const user = userEvent.setup();
  const playground = (props) => (
    <TestPlayground
      templateId="template-1"
      evalType="llm"
      isComposite={isComposite}
      unsavedChanges={unsavedChanges}
      onVersionSelect={onVersionSelect}
      {...props}
    />
  );
  const { rerender } = render(playground());
  await user.click(screen.getByText("Versions"));
  const actions = screen.getAllByRole("button", { name: "Actions" });
  expect(actions).toHaveLength(versions.length);
  // The second row is V1, the older, non-default version.
  await user.click(actions[1]);
  return {
    user,
    menu: screen.getByRole("menu"),
    rerender: (props) => rerender(playground(props)),
  };
}

describe("Version menu", () => {
  it("offers Set as Default and Restore Version on a single evaluator's older version", async () => {
    const { menu } = await openOlderVersionMenu({ isComposite: false });

    expect(
      within(menu).getByRole("menuitem", { name: "Set as Default" }),
    ).toBeInTheDocument();
    expect(
      within(menu).getByRole("menuitem", { name: "Restore Version" }),
    ).toBeInTheDocument();
  });

  it("offers Set as Default and Restore Version on a composite's older version", async () => {
    const { menu } = await openOlderVersionMenu({ isComposite: true });

    expect(
      within(menu).getByRole("menuitem", { name: "Set as Default" }),
    ).toBeInTheDocument();
    expect(
      within(menu).getByRole("menuitem", { name: "Restore Version" }),
    ).toBeInTheDocument();
  });

  it("sets a composite's version as default, then views it", async () => {
    const onVersionSelect = vi.fn();
    const { user, menu } = await openOlderVersionMenu({
      isComposite: true,
      onVersionSelect,
    });

    await user.click(
      within(menu).getByRole("menuitem", { name: "Set as Default" }),
    );

    await waitFor(() =>
      expect(onVersionSelect).toHaveBeenCalledWith(versions[1]),
    );
    expect(mocks.setDefault).toHaveBeenCalledWith("version-1");
  });

  it("sets a single evaluator's version as default without changing what the page views", async () => {
    const onVersionSelect = vi.fn();
    const { user, menu } = await openOlderVersionMenu({
      isComposite: false,
      onVersionSelect,
    });

    await user.click(
      within(menu).getByRole("menuitem", { name: "Set as Default" }),
    );

    await waitFor(() =>
      expect(mocks.notify).toHaveBeenCalledWith("V1 set as default", {
        variant: "success",
      }),
    );
    expect(mocks.setDefault).toHaveBeenCalledWith("version-1");
    expect(onVersionSelect).not.toHaveBeenCalled();
  });

  it("shows the server's reason when it refuses, and doesn't view the version", async () => {
    const reason = "V1 can't be the default: its evaluator Tone was deleted.";
    mocks.setDefault.mockRejectedValue({
      statusCode: 400,
      status: false,
      message: reason,
      result: reason,
    });
    const onVersionSelect = vi.fn();
    const { user, menu } = await openOlderVersionMenu({
      isComposite: true,
      onVersionSelect,
    });

    await user.click(
      within(menu).getByRole("menuitem", { name: "Set as Default" }),
    );

    await waitFor(() =>
      expect(mocks.notify).toHaveBeenCalledWith(reason, { variant: "error" }),
    );
    expect(onVersionSelect).not.toHaveBeenCalled();
  });

  it("shows the fixed text when the server fails", async () => {
    mocks.setDefault.mockRejectedValue({
      statusCode: 500,
      message: "Internal Server Error",
    });
    const { user, menu } = await openOlderVersionMenu({ isComposite: true });

    await user.click(
      within(menu).getByRole("menuitem", { name: "Set as Default" }),
    );

    await waitFor(() =>
      expect(mocks.notify).toHaveBeenCalledWith(
        "Failed to set default version",
        { variant: "error" },
      ),
    );
  });

  it("disables Set as Default on a composite while its form has unsaved changes, and says why", async () => {
    const { menu } = await openOlderVersionMenu({
      isComposite: true,
      unsavedChanges: true,
    });

    const item = within(menu).getByRole("menuitem", { name: /Set as Default/ });
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveTextContent("Save or discard your changes first");
    // A click that reaches the item anyway sends nothing.
    fireEvent.click(item);
    expect(mocks.setDefault).not.toHaveBeenCalled();
  });

  it("leaves a single evaluator's Set as Default enabled while its form has unsaved changes", async () => {
    const { menu } = await openOlderVersionMenu({
      isComposite: false,
      unsavedChanges: true,
    });

    const item = within(menu).getByRole("menuitem", { name: "Set as Default" });
    expect(item).not.toHaveAttribute("aria-disabled");
    expect(item).not.toHaveTextContent("Save or discard your changes first");
  });

  it("doesn't view a composite's version over an edit made while Set as Default was on its way", async () => {
    let answer;
    mocks.setDefault.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const onVersionSelect = vi.fn();
    const { user, menu, rerender } = await openOlderVersionMenu({
      isComposite: true,
      onVersionSelect,
    });

    await user.click(
      within(menu).getByRole("menuitem", { name: "Set as Default" }),
    );
    rerender({ unsavedChanges: true });
    await act(async () => {
      answer({ id: "version-1", version_number: 1, is_default: true });
    });

    expect(mocks.notify).toHaveBeenCalledWith("V1 set as default", {
      variant: "success",
    });
    expect(onVersionSelect).not.toHaveBeenCalled();
  });
});
