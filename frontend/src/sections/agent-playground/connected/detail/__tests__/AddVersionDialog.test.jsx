import { useEffect, useRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import AddVersionDialog from "../AddVersionDialog";

const mockSnackbar = vi.fn();
const mockMutate = vi.fn();
// As react-query does: a mutate call's own callbacks run only while the
// component that holds the mutation is still mounted.
const useMockChangeVersion = () => {
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  return {
    isPending: false,
    mutate: (body, callbacks) =>
      mockMutate(body, {
        onSuccess: (...args) =>
          mounted.current && callbacks?.onSuccess(...args),
        onError: (...args) => mounted.current && callbacks?.onError(...args),
      }),
  };
};
const mockVersion = { current: {} };
// The saved version (ver-3) as the dialog reads it while its check runs.
const mockSaved = { current: {} };
const mockUseAgentVersion = vi.fn((_agentId, versionId) =>
  versionId === "ver-3" ? mockSaved.current : mockVersion.current,
);

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: mockSnackbar }),
}));

const mockSetProduction = vi.fn();

vi.mock("src/api/agents/agentDetail", () => ({
  useAgentVersion: (...args) => mockUseAgentVersion(...args),
  useChangeVersion: (...args) => useMockChangeVersion(...args),
  useSetProduction: () => ({ mutate: mockSetProduction, isPending: false }),
}));

const AGENT = {
  id: "a1",
  description: "You are a booking assistant.",
  versionCount: 2,
};

const LIVE_AGENT = { ...AGENT, description: "old", activeVersionId: "ver-2" };

const renderDialog = (agent = AGENT) => {
  const onClose = vi.fn();
  render(<AddVersionDialog agent={agent} open onClose={onClose} />);
  return onClose;
};

const save = () => screen.getByRole("button", { name: "Save as v3" });

beforeEach(() => {
  mockSnackbar.mockReset();
  mockMutate.mockReset();
  mockSetProduction.mockReset();
  mockVersion.current = { isLoading: false, isError: false };
  mockSaved.current = {
    isLoading: false,
    isError: false,
    data: { check: "passed", checkFailure: null },
  };
});

describe("AddVersionDialog", () => {
  it("starts from the production version's prompt", () => {
    mockVersion.current = {
      isLoading: false,
      isError: false,
      data: { config: { description: "live prompt" } },
    };
    renderDialog(LIVE_AGENT);
    expect(screen.getByTestId("add-version-prompt")).toHaveValue("live prompt");
  });

  it("starts from the agent's prompt when nothing is in production", () => {
    renderDialog();
    expect(screen.getByTestId("add-version-prompt")).toHaveValue(
      "You are a booking assistant.",
    );
  });

  // `preflight_status` is null for a version made before versions were checked
  // (test_harness_versioning_api.py): the server lets a checked one replace it.
  it.each([
    [null, /v3 becomes production as soon as its check passes/],
    ["legacy", /then you can set it as production/],
    ["passed", /then you can set it as production/],
  ])(
    "says who decides on production when the current version's check is %s",
    async (status, words) => {
      const { mapVersionDetail } = await vi.importActual(
        "src/api/agents/agentDetail",
      );
      mockVersion.current = {
        isLoading: false,
        isError: false,
        data: mapVersionDetail({
          id: "ver-2",
          version_number: 2,
          status: "active",
          is_active: true,
          preflight_status: status,
          configuration_snapshot: { description: "live prompt" },
        }),
      };
      renderDialog(LIVE_AGENT);
      expect(screen.getByText(words)).toBeInTheDocument();
    },
  );

  it("says that the version becomes production when none is", () => {
    renderDialog();
    expect(
      screen.getByText(/v3 becomes production as soon as its check passes/),
    ).toBeInTheDocument();
  });

  it("shows a spinner while the production version loads", () => {
    mockVersion.current = { isLoading: true, isError: false };
    renderDialog(LIVE_AGENT);
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    expect(screen.queryByTestId("add-version-prompt")).not.toBeInTheDocument();
  });

  it("says when the production version couldn't load", () => {
    mockVersion.current = { isLoading: false, isError: true };
    renderDialog(LIVE_AGENT);
    expect(
      screen.getByText(/Couldn't load this agent's current version/),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("add-version-prompt")).not.toBeInTheDocument();
  });

  it("saves the edited prompt as a new version", () => {
    mockMutate.mockImplementation((_body, { onSuccess }) =>
      onSuccess({
        version: { id: "ver-3", version_name_display: "v3", is_active: true },
        up_to_date: false,
      }),
    );
    const onClose = renderDialog();

    fireEvent.change(screen.getByTestId("add-version-prompt"), {
      target: { value: "You are a hotel booking assistant." },
    });
    fireEvent.click(save());

    expect(mockMutate.mock.calls[0][0]).toEqual({
      kind: "manual",
      prompt: "You are a hotel booking assistant.",
    });
    expect(onClose).toHaveBeenCalled();
    expect(mockSnackbar).toHaveBeenCalledWith(
      "v3 created from the new prompt",
      {
        variant: "success",
      },
    );
  });

  it("says the prompt is already a version instead of making a new one", () => {
    mockMutate.mockImplementation((_body, { onSuccess }) =>
      onSuccess({ version: { version_name_display: "v2" }, up_to_date: true }),
    );
    renderDialog();

    fireEvent.click(save());

    expect(mockSnackbar).toHaveBeenCalledWith("v2 already has this prompt", {
      variant: "info",
    });
  });

  it("stays open and says why a save was refused", () => {
    mockMutate.mockImplementation((_body, { onError }) =>
      onError({ response: { data: { detail: "The prompt is too long" } } }),
    );
    const onClose = renderDialog();

    fireEvent.click(save());

    expect(onClose).not.toHaveBeenCalled();
    expect(mockSnackbar).toHaveBeenCalledWith("The prompt is too long", {
      variant: "error",
    });
  });

  describe("a saved version that is not in production", () => {
    const saveDraft = ({ upToDate = false } = {}) => {
      mockMutate.mockImplementation((_body, { onSuccess }) =>
        onSuccess({
          version: {
            id: "ver-3",
            version_name_display: "v3",
            is_active: false,
          },
          up_to_date: upToDate,
        }),
      );
      const onClose = renderDialog();
      fireEvent.change(screen.getByTestId("add-version-prompt"), {
        target: { value: "You are a hotel booking assistant." },
      });
      fireEvent.click(save());
      return onClose;
    };
    const forBuildsButton = () =>
      screen.getByRole("button", { name: "Use this version for builds" });

    it("stays open, says builds use production and leaves production alone", () => {
      const onClose = saveDraft();

      expect(onClose).not.toHaveBeenCalled();
      expect(
        screen.getByTestId("add-version-not-production"),
      ).toHaveTextContent("v3 is not in production");
      expect(forBuildsButton()).toBeEnabled();
      expect(mockSetProduction).not.toHaveBeenCalled();
    });

    it("offers the existing draft when it already has this prompt", () => {
      const onClose = saveDraft({ upToDate: true });

      expect(mockSnackbar).toHaveBeenCalledWith("v3 already has this prompt", {
        variant: "info",
      });
      expect(onClose).not.toHaveBeenCalled();
      expect(forBuildsButton()).toBeEnabled();
      expect(mockSetProduction).not.toHaveBeenCalled();
    });

    it("says when the saved check could not be read", () => {
      mockSaved.current = { isError: true, data: undefined };
      saveDraft();

      expect(
        screen.getByTestId("add-version-check-unreadable"),
      ).toHaveTextContent("Couldn't read v3's check");
      expect(forBuildsButton()).toBeDisabled();
    });

    it.each([
      ["is pending", { data: { check: "pending", checkFailure: null } }],
      ["has not been read yet", { isLoading: true, data: undefined }],
    ])("won't make it production while its check %s", (_, savedVersion) => {
      mockSaved.current = {
        isLoading: false,
        isError: false,
        ...savedVersion,
      };
      saveDraft();

      const checking = screen.getByRole("button", { name: "Checking v3…" });
      expect(checking).toBeDisabled();
      expect(
        screen.queryByRole("button", { name: "Use this version for builds" }),
      ).toBeNull();
      fireEvent.click(checking);
      expect(mockSetProduction).not.toHaveBeenCalled();
    });

    it.each(["passed", "legacy"])(
      "offers it for builds once its check is %s",
      (check) => {
        mockSaved.current = {
          isLoading: false,
          isError: false,
          data: { check, checkFailure: null },
        };
        saveDraft();

        expect(forBuildsButton()).toBeEnabled();
        expect(screen.queryByTestId("add-version-check-failed")).toBeNull();
      },
    );

    it("says it is now in production once its check passed", () => {
      // With no production version, a version whose check passes becomes
      // production by itself.
      mockSaved.current = {
        isLoading: false,
        isError: false,
        data: { check: "passed", checkFailure: null, isActive: true },
      };
      const onClose = saveDraft();

      expect(screen.getByTestId("add-version-in-production")).toHaveTextContent(
        "v3 passed its check and is now in production",
      );
      expect(screen.queryByTestId("add-version-not-production")).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Use this version for builds" }),
      ).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Done" }));
      expect(onClose).toHaveBeenCalled();
      expect(mockSetProduction).not.toHaveBeenCalled();
    });

    it("never offers a version with no check, which a build would refuse", () => {
      mockSaved.current = {
        isLoading: false,
        isError: false,
        data: { check: null, checkFailure: null },
      };
      saveDraft();

      expect(screen.queryByRole("button", { name: "Checking v3…" })).toBeNull();
      expect(screen.getByTestId("add-version-unchecked")).toHaveTextContent(
        "v3 has no check, so builds can't use it.",
      );
      expect(forBuildsButton()).toBeDisabled();
      fireEvent.click(forBuildsButton());
      expect(mockSetProduction).not.toHaveBeenCalled();
    });

    it("keeps the choice when production changes while it is open", () => {
      mockMutate.mockImplementation((_body, { onSuccess }) =>
        onSuccess({
          version: {
            id: "ver-3",
            version_name_display: "v3",
            is_active: false,
          },
          up_to_date: false,
        }),
      );
      mockVersion.current = {
        isLoading: false,
        isError: false,
        data: { config: { description: "live prompt" } },
      };
      const onClose = vi.fn();
      const { rerender } = render(
        <AddVersionDialog agent={LIVE_AGENT} open onClose={onClose} />,
      );
      fireEvent.click(save());
      expect(forBuildsButton()).toBeEnabled();

      // The agent is read again with another production version, still loading.
      mockVersion.current = { isLoading: true, isError: false };
      rerender(
        <AddVersionDialog
          agent={{ ...LIVE_AGENT, activeVersionId: "ver-4", versionCount: 4 }}
          open
          onClose={onClose}
        />,
      );

      expect(screen.queryByRole("progressbar")).toBeNull();
      expect(
        screen.getByTestId("add-version-not-production"),
      ).toHaveTextContent("v3 is not in production");
      expect(forBuildsButton()).toBeEnabled();
      expect(onClose).not.toHaveBeenCalled();
    });

    it("keeps the saved version when production is read again during Save", () => {
      let finish;
      mockMutate.mockImplementation((_body, callbacks) => {
        finish = callbacks;
      });
      mockVersion.current = {
        isLoading: false,
        isError: false,
        data: { config: { description: "live prompt" } },
      };
      const onClose = vi.fn();
      const { rerender } = render(
        <AddVersionDialog agent={LIVE_AGENT} open onClose={onClose} />,
      );
      fireEvent.click(save());

      // The save's refresh reads another production version before it answers.
      mockVersion.current = { isLoading: true, isError: false };
      rerender(
        <AddVersionDialog
          agent={{ ...LIVE_AGENT, activeVersionId: "ver-4", versionCount: 4 }}
          open
          onClose={onClose}
        />,
      );
      act(() =>
        finish.onSuccess({
          version: {
            id: "ver-3",
            version_name_display: "v3",
            is_active: false,
          },
          up_to_date: false,
        }),
      );

      expect(screen.queryByRole("progressbar")).toBeNull();
      expect(
        screen.getByTestId("add-version-not-production"),
      ).toHaveTextContent("v3 is not in production");
      expect(forBuildsButton()).toBeEnabled();
      expect(onClose).not.toHaveBeenCalled();
    });

    it("reads the saved version's check again while it is pending", () => {
      saveDraft();

      expect(mockUseAgentVersion).toHaveBeenCalledWith("a1", "ver-3", {
        pollCheck: true,
      });
    });

    it("says why its check failed and won't make it production", () => {
      mockSaved.current = {
        isLoading: false,
        isError: false,
        data: {
          check: "failed",
          checkFailure: { message: "The LiveKit key was refused" },
        },
      };
      saveDraft();

      expect(forBuildsButton()).toBeDisabled();
      expect(screen.getByTestId("add-version-check-failed")).toHaveTextContent(
        "v3's check failed: The LiveKit key was refused",
      );
    });

    it("keeps a version out of production when its check is discarded", () => {
      mockSaved.current = { data: { check: "discarded", checkFailure: null } };
      saveDraft();

      expect(screen.getByTestId("add-version-check-failed")).toHaveTextContent(
        "v3's check failed, so it can't be production.",
      );
      expect(forBuildsButton()).toBeDisabled();
    });

    it("makes it production only when asked", () => {
      mockSetProduction.mockImplementation((_vars, { onSuccess }) =>
        onSuccess({}),
      );
      const onClose = saveDraft();

      fireEvent.click(forBuildsButton());

      expect(mockSetProduction.mock.calls[0][0]).toEqual({
        versionId: "ver-3",
      });
      expect(onClose).toHaveBeenCalled();
      expect(mockSnackbar).toHaveBeenCalledWith(
        "v3 is now in production; builds use it",
        { variant: "success" },
      );
    });

    it("stays open and says why production couldn't change", () => {
      // The check passed; the server can still refuse the move.
      mockSetProduction.mockImplementation((_vars, { onError }) =>
        onError({
          response: { data: { detail: "An environment manages this agent" } },
        }),
      );
      const onClose = saveDraft();

      fireEvent.click(forBuildsButton());

      expect(onClose).not.toHaveBeenCalled();
      expect(mockSnackbar).toHaveBeenCalledWith(
        "An environment manages this agent",
        { variant: "error" },
      );
    });

    it("closes without changing production on Not now", () => {
      const onClose = saveDraft();

      fireEvent.click(screen.getByRole("button", { name: "Not now" }));

      expect(onClose).toHaveBeenCalled();
      expect(mockSetProduction).not.toHaveBeenCalled();
    });
  });

  it("won't save an empty prompt", () => {
    renderDialog();
    fireEvent.change(screen.getByTestId("add-version-prompt"), {
      target: { value: "   " },
    });
    expect(save()).toBeDisabled();
  });
});
