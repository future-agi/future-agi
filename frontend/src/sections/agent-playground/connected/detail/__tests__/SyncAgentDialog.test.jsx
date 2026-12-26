import { useEffect, useRef } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import SyncAgentDialog from "../SyncAgentDialog";
import { PROMPT_MAX } from "../syncAgentValues";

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
const mockSetProduction = vi.fn();
const mockVersion = { current: {} };
// The saved version (ver-3) as the dialog reads it while its check runs.
const mockSaved = { current: {} };

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: mockSnackbar }),
}));

vi.mock("src/api/agents/agentDetail", () => ({
  useAgentVersion: (_agentId, versionId) =>
    versionId === "ver-3" ? mockSaved.current : mockVersion.current,
  useChangeVersion: (...args) => useMockChangeVersion(...args),
  useSetProduction: () => ({ mutate: mockSetProduction, isPending: false }),
}));

const PHONE_AGENT = {
  id: "a1",
  source: "phone",
  activeVersionId: "ver-2",
  versionCount: 2,
};

const LIVEKIT_AGENT = { ...PHONE_AGENT, source: "livekit" };

const CONFIG = {
  description: "You answer refill calls.",
  contact_number: "+14155550100",
  livekit_agent_name: "front-desk",
  target_speaks_first: true,
};

const loaded = (config = CONFIG, check = "passed") => {
  mockVersion.current = {
    isLoading: false,
    isError: false,
    data: { config, check },
  };
};

const renderDialog = (agent = PHONE_AGENT) => {
  const onClose = vi.fn();
  render(<SyncAgentDialog agent={agent} onClose={onClose} />);
  return onClose;
};

const save = () => screen.getByRole("button", { name: "Save as v3" });

beforeEach(() => {
  mockSnackbar.mockReset();
  mockMutate.mockReset();
  mockSetProduction.mockReset();
  mockSaved.current = {
    isLoading: false,
    isError: false,
    data: { check: "passed", checkFailure: null },
  };
  loaded();
});

describe("SyncAgentDialog", () => {
  it("shows a spinner while the version loads", () => {
    mockVersion.current = { isLoading: true, isError: false };
    renderDialog();
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    expect(screen.queryByTestId("sync-agent-prompt")).not.toBeInTheDocument();
  });

  it("says when the version couldn't load", () => {
    mockVersion.current = { isLoading: false, isError: true };
    renderDialog();
    expect(
      screen.getByText(/Couldn't load this agent's current version/),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("sync-agent-prompt")).not.toBeInTheDocument();
  });

  it("fills a phone agent's prompt, number and who speaks first", () => {
    renderDialog();
    expect(screen.getByTestId("sync-agent-prompt")).toHaveValue(
      "You answer refill calls.",
    );
    expect(screen.getByLabelText(/Phone number/)).toHaveValue("+14155550100");
    expect(screen.getByLabelText("Agent speaks first")).toBeChecked();
    expect(screen.queryByLabelText(/LiveKit agent name/)).toBeNull();
  });

  it("won't save until something changes", () => {
    renderDialog();
    expect(save()).toBeDisabled();
    fireEvent.click(screen.getByLabelText("Agent speaks first"));
    expect(save()).toBeEnabled();
  });

  it("allows saving unchanged settings when the active version has no runtime check yet", () => {
    loaded(CONFIG, null);
    renderDialog(LIVEKIT_AGENT);
    expect(save()).toBeEnabled();
    fireEvent.click(save());
    expect(mockMutate).toHaveBeenCalledWith(
      { kind: "manual", prompt: "You answer refill calls." },
      expect.any(Object),
    );
  });

  it("counts the trimmed prompt in the character counter, matching validation", () => {
    renderDialog();
    const prompt = screen.getByTestId("sync-agent-prompt");
    const padded = `   ${"a".repeat(PROMPT_MAX - 2)}   `;
    fireEvent.change(prompt, { target: { value: padded } });
    fireEvent.blur(prompt);

    const expectedCount = `${(PROMPT_MAX - 2).toLocaleString()} / ${PROMPT_MAX.toLocaleString()}`;
    expect(screen.getByText(new RegExp(expectedCount))).toBeInTheDocument();
    expect(
      screen.queryByText(
        new RegExp(`Keep it under ${PROMPT_MAX.toLocaleString()} characters`),
      ),
    ).not.toBeInTheDocument();
    expect(save()).toBeEnabled();
  });

  it("shows why a number is wrong after leaving the field and won't save it", () => {
    renderDialog();
    const phone = screen.getByTestId("sync-agent-phone");
    fireEvent.change(phone, { target: { value: "+1415" } });
    expect(
      screen.queryByText("Enter exactly 10 digits after +1"),
    ).not.toBeInTheDocument();
    fireEvent.blur(phone);
    expect(
      screen.getByText("Enter exactly 10 digits after +1"),
    ).toBeInTheDocument();
    expect(save()).toBeDisabled();
  });

  it("saves only what changed", () => {
    mockMutate.mockImplementation((_body, { onSuccess }) =>
      onSuccess({ version: { version_name_display: "v3" }, up_to_date: false }),
    );
    const onClose = renderDialog();

    fireEvent.change(screen.getByTestId("sync-agent-phone"), {
      target: { value: " +14155550199 " },
    });
    fireEvent.click(screen.getByLabelText("Agent speaks first"));
    fireEvent.click(save());

    expect(mockMutate).toHaveBeenCalledTimes(1);
    expect(mockMutate.mock.calls[0][0]).toEqual({
      kind: "manual",
      settings: { phone_number: "+14155550199", target_speaks_first: false },
    });
    expect(onClose).toHaveBeenCalled();
    expect(mockSnackbar).toHaveBeenCalledWith(
      "v3 created; environments using this agent will offer a rebuild",
      { variant: "success" },
    );
  });

  it.each([
    [false, ["ver-3"]],
    [true, []],
  ])(
    "reports a made version only when it is new (up to date: %s)",
    (upToDate, made) => {
      mockMutate.mockImplementation((_body, { onSuccess }) =>
        onSuccess({
          version: { id: "ver-3", version_name_display: "v3", is_active: true },
          up_to_date: upToDate,
        }),
      );
      const onMade = vi.fn();
      render(
        <SyncAgentDialog
          agent={PHONE_AGENT}
          onClose={vi.fn()}
          onMade={onMade}
        />,
      );
      fireEvent.click(screen.getByLabelText("Agent speaks first"));
      fireEvent.click(save());

      expect(onMade.mock.calls.map(([id]) => id)).toEqual(made);
    },
  );

  it("asks a LiveKit agent for its worker name, not a number", () => {
    renderDialog(LIVEKIT_AGENT);
    expect(screen.getByLabelText(/LiveKit agent name/)).toHaveValue(
      "front-desk",
    );
    expect(screen.queryByLabelText(/Phone number/)).toBeNull();
  });

  describe.each([
    ["phone", PHONE_AGENT],
    ["LiveKit", LIVEKIT_AGENT],
  ])("a saved %s version that is not in production", (_, agent) => {
    const forBuildsButton = () =>
      screen.getByRole("button", { name: "Use this version for builds" });
    const saveDraft = () => {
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
      const onClose = vi.fn();
      const view = render(<SyncAgentDialog agent={agent} onClose={onClose} />);
      fireEvent.click(screen.getByLabelText("Agent speaks first"));
      fireEvent.click(save());
      return { onClose, view };
    };

    it("stays open and offers it for builds once its check passed", () => {
      mockSetProduction.mockImplementation((_vars, { onSuccess }) =>
        onSuccess({}),
      );
      const { onClose } = saveDraft();

      expect(onClose).not.toHaveBeenCalled();
      expect(
        screen.getByTestId("add-version-not-production"),
      ).toHaveTextContent("v3 is not in production");
      fireEvent.click(forBuildsButton());
      expect(mockSetProduction.mock.calls[0][0]).toEqual({
        versionId: "ver-3",
      });
      expect(onClose).toHaveBeenCalled();
    });

    it("won't offer it while its check is pending", () => {
      mockSaved.current = {
        isLoading: false,
        isError: false,
        data: { check: "pending", checkFailure: null },
      };
      saveDraft();

      expect(
        screen.getByRole("button", { name: "Checking v3…" }),
      ).toBeDisabled();
      expect(mockSetProduction).not.toHaveBeenCalled();
    });

    it("keeps the choice when production changes while it is open", () => {
      const { onClose, view } = saveDraft();

      mockVersion.current = { isLoading: true, isError: false };
      view.rerender(
        <SyncAgentDialog
          agent={{ ...agent, activeVersionId: "ver-4", versionCount: 4 }}
          onClose={onClose}
        />,
      );

      expect(screen.queryByRole("progressbar")).toBeNull();
      expect(forBuildsButton()).toBeEnabled();
      expect(onClose).not.toHaveBeenCalled();
    });

    it("keeps the saved version when production is read again during Save", () => {
      let finish;
      mockMutate.mockImplementation((_body, callbacks) => {
        finish = callbacks;
      });
      const onClose = vi.fn();
      const view = render(<SyncAgentDialog agent={agent} onClose={onClose} />);
      fireEvent.click(screen.getByLabelText("Agent speaks first"));
      fireEvent.click(save());

      // The save's refresh reads another production version before it answers.
      mockVersion.current = { isLoading: true, isError: false };
      view.rerender(
        <SyncAgentDialog
          agent={{ ...agent, activeVersionId: "ver-4", versionCount: 4 }}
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
  });
});
