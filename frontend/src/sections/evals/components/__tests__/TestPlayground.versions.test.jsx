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
  setDefaultPending: false,
  notify: vi.fn(),
}));

// Two saved versions: V2 is the default, V1 is older.
const versions = [
  { id: "version-2", version_number: 2, is_default: true },
  { id: "version-1", version_number: 1, is_default: false },
];
const versionsData = { versions };

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("../../hooks/useEvalVersions", () => ({
  useEvalVersions: () => ({ data: versionsData }),
  useSetDefaultVersion: () => ({
    mutateAsync: mocks.setDefault,
    isPending: mocks.setDefaultPending,
  }),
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
  mocks.setDefaultPending = false;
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
  templateId = "template-1",
}) {
  const user = userEvent.setup();
  const playground = (props) => (
    <TestPlayground
      templateId={templateId}
      evalType="llm"
      isComposite={isComposite}
      unsavedChanges={unsavedChanges}
      onVersionSelect={onVersionSelect}
      {...props}
    />
  );
  const { rerender, unmount } = render(playground());
  await user.click(screen.getByText("Versions"));
  const actions = screen.getAllByRole("button", { name: "Actions" });
  expect(actions).toHaveLength(versions.length);
  // The second row is V1, the older, non-default version.
  await user.click(actions[1]);
  return {
    user,
    menu: screen.getByRole("menu"),
    rerender: (props) => rerender(playground(props)),
    unmount,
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

  it("sets a composite's version as default, then views it as default", async () => {
    const onVersionSelect = vi.fn();
    const { user, menu } = await openOlderVersionMenu({
      isComposite: true,
      onVersionSelect,
    });

    await user.click(
      within(menu).getByRole("menuitem", { name: "Set as Default" }),
    );

    await waitFor(() =>
      expect(onVersionSelect).toHaveBeenCalledWith({
        ...versions[1],
        is_default: true,
        isDefault: true,
        activated: true,
      }),
    );
    expect(mocks.setDefault).toHaveBeenCalledWith({
      templateId: "template-1",
      versionId: "version-1",
    });
  });

  it("sets a single evaluator's version as default, then views it as default", async () => {
    const onVersionSelect = vi.fn();
    const { user, menu } = await openOlderVersionMenu({
      isComposite: false,
      onVersionSelect,
    });

    await user.click(
      within(menu).getByRole("menuitem", { name: "Set as Default" }),
    );

    await waitFor(() =>
      expect(onVersionSelect).toHaveBeenCalledWith({
        ...versions[1],
        is_default: true,
        isDefault: true,
        activated: true,
      }),
    );
    expect(mocks.notify).toHaveBeenCalledWith("V1 set as default", {
      variant: "success",
    });
    expect(mocks.setDefault).toHaveBeenCalledWith({
      templateId: "template-1",
      versionId: "version-1",
    });
  });

  it.each([false, true])(
    "shows the server's reason when it refuses (isComposite=%s), and doesn't view the version",
    async (isComposite) => {
      const reason = "V1 can't be the default: its evaluator Tone was deleted.";
      mocks.setDefault.mockRejectedValue({
        statusCode: 400,
        status: false,
        message: reason,
        result: reason,
      });
      const onVersionSelect = vi.fn();
      const { user, menu } = await openOlderVersionMenu({
        isComposite,
        onVersionSelect,
      });

      await user.click(
        within(menu).getByRole("menuitem", { name: "Set as Default" }),
      );

      await waitFor(() =>
        expect(mocks.notify).toHaveBeenCalledWith(reason, { variant: "error" }),
      );
      expect(onVersionSelect).not.toHaveBeenCalled();
    },
  );

  it.each([false, true])(
    "shows the fixed text when the server fails (isComposite=%s)",
    async (isComposite) => {
      mocks.setDefault.mockRejectedValue({
        statusCode: 500,
        message: "Internal Server Error",
      });
      const onVersionSelect = vi.fn();
      const { user, menu } = await openOlderVersionMenu({
        isComposite,
        onVersionSelect,
      });

      await user.click(
        within(menu).getByRole("menuitem", { name: "Set as Default" }),
      );

      await waitFor(() =>
        expect(mocks.notify).toHaveBeenCalledWith(
          "Failed to set default version",
          { variant: "error" },
        ),
      );
      expect(onVersionSelect).not.toHaveBeenCalled();
    },
  );

  it.each([false, true])(
    "disables Set as Default while the form has unsaved changes (isComposite=%s), and says why",
    async (isComposite) => {
      const { menu } = await openOlderVersionMenu({
        isComposite,
        unsavedChanges: true,
      });

      const item = within(menu).getByRole("menuitem", {
        name: /Set as Default/,
      });
      expect(item).toHaveAttribute("aria-disabled", "true");
      expect(item).toHaveTextContent("Save or discard your changes first");
      // A click that reaches the item anyway sends nothing.
      fireEvent.click(item);
      expect(mocks.setDefault).not.toHaveBeenCalled();
    },
  );

  it.each([false, true])(
    "doesn't view the version over an edit made while Set as Default was on its way (isComposite=%s)",
    async (isComposite) => {
      let answer;
      mocks.setDefault.mockReturnValue(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      const onVersionSelect = vi.fn();
      const { user, menu, rerender } = await openOlderVersionMenu({
        isComposite,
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
    },
  );

  it.each([false, true])(
    "keeps success and error toasts after unmount while skipping version selection (isComposite=%s)",
    async (isComposite) => {
      let resolveReq;
      mocks.setDefault.mockReturnValueOnce(
        new Promise((resolve) => {
          resolveReq = resolve;
        }),
      );
      const onVersionSelect = vi.fn();
      const { user, menu, unmount } = await openOlderVersionMenu({
        isComposite,
        onVersionSelect,
      });

      await user.click(
        within(menu).getByRole("menuitem", { name: "Set as Default" }),
      );
      unmount();
      await act(async () => {
        resolveReq({ id: "version-1", version_number: 1, is_default: true });
      });

      expect(mocks.notify).toHaveBeenCalledWith("V1 set as default", {
        variant: "success",
      });
      expect(onVersionSelect).not.toHaveBeenCalled();

      mocks.notify.mockClear();
      let rejectReq;
      mocks.setDefault.mockReturnValueOnce(
        new Promise((_resolve, reject) => {
          rejectReq = reject;
        }),
      );
      const second = await openOlderVersionMenu({
        isComposite,
        onVersionSelect,
      });
      await second.user.click(
        within(second.menu).getByRole("menuitem", { name: "Set as Default" }),
      );
      second.unmount();
      await act(async () => {
        rejectReq({ statusCode: 500, message: "Internal Server Error" });
      });

      expect(mocks.notify).toHaveBeenCalledWith(
        "Failed to set default version",
        {
          variant: "error",
        },
      );
      expect(onVersionSelect).not.toHaveBeenCalled();
    },
  );

  it.each([false, true])(
    "skips version selection if templateId changes while Set as Default is in flight (isComposite=%s)",
    async (isComposite) => {
      let answer;
      mocks.setDefault.mockReturnValue(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      const onVersionSelect = vi.fn();
      const { user, menu, rerender } = await openOlderVersionMenu({
        isComposite,
        templateId: "template-1",
        onVersionSelect,
      });

      await user.click(
        within(menu).getByRole("menuitem", { name: "Set as Default" }),
      );
      rerender({ templateId: "template-2" });
      await act(async () => {
        answer({ id: "version-1", version_number: 1, is_default: true });
      });

      expect(mocks.notify).toHaveBeenCalledWith("V1 set as default", {
        variant: "success",
      });
      expect(onVersionSelect).not.toHaveBeenCalled();
    },
  );

  it.each([false, true])(
    "does not override a newer version click when an in-flight Set as Default resolves (isComposite=%s)",
    async (isComposite) => {
      let answer;
      mocks.setDefault.mockReturnValue(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      const onVersionSelect = vi.fn();
      const { user, menu } = await openOlderVersionMenu({
        isComposite,
        onVersionSelect,
      });

      await user.click(
        within(menu).getByRole("menuitem", { name: "Set as Default" }),
      );
      await user.click(screen.getByText("V2"));
      expect(onVersionSelect).toHaveBeenCalledTimes(1);
      expect(onVersionSelect).toHaveBeenCalledWith(versions[0]);

      await act(async () => {
        answer({ id: "version-1", version_number: 1, is_default: true });
      });

      expect(mocks.notify).toHaveBeenCalledWith("V1 set as default", {
        variant: "success",
      });
      expect(onVersionSelect).toHaveBeenCalledTimes(1);
    },
  );

  it("does not highlight the activated version row when no onVersionSelect handler is provided", async () => {
    let answer;
    mocks.setDefault.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const { user, menu } = await openOlderVersionMenu({
      isComposite: false,
      onVersionSelect: null,
    });

    await user.click(
      within(menu).getByRole("menuitem", { name: "Set as Default" }),
    );
    await act(async () => {
      answer({ id: "version-1", version_number: 1, is_default: true });
    });

    expect(mocks.notify).toHaveBeenCalledWith("V1 set as default", {
      variant: "success",
    });
    expect(screen.queryByText("Viewing")).not.toBeInTheDocument();
  });

  it("ignores synchronous double clicks on Set as Default while a request is in flight", async () => {
    let answer;
    mocks.setDefault.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const { menu } = await openOlderVersionMenu({ isComposite: false });
    const item = within(menu).getByRole("menuitem", { name: "Set as Default" });

    act(() => {
      fireEvent.click(item);
      fireEvent.click(item);
    });

    expect(mocks.setDefault).toHaveBeenCalledTimes(1);
    await act(async () => {
      answer({ id: "version-1", version_number: 1, is_default: true });
    });
  });

  it("disables Set as Default while the mutation is pending without showing the unsaved-changes hint", async () => {
    mocks.setDefaultPending = true;
    const { menu } = await openOlderVersionMenu({
      isComposite: false,
      unsavedChanges: false,
    });
    const item = within(menu).getByRole("menuitem", { name: "Set as Default" });

    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(
      within(menu).queryByText("Save or discard your changes first"),
    ).not.toBeInTheDocument();

    fireEvent.click(item);
    expect(mocks.setDefault).not.toHaveBeenCalled();
  });
});
