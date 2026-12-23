import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useForm } from "react-hook-form";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import { render } from "src/utils/test-utils";
import NextStepButton from "../CreateNewAgent/NextStepButton";
import CreateNewAgentDefinitionView from "../CreateNewAgentDefinitionView";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal<typeof import("src/utils/axios")>()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ orgLimit: {} }),
}));
vi.mock("src/api/knowledge-base/files", () => ({
  useKnowledgeBaseList: () => ({ data: [] }),
}));
vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({ default: () => null }),
);
vi.mock("../CreateNewAgent/AgentVideoPlayerModal", () => ({
  default: () => null,
}));
const { enqueueSnackbar } = vi.hoisted(() => ({ enqueueSnackbar: vi.fn() }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal<typeof import("notistack")>()),
  useSnackbar: () => ({ enqueueSnackbar }),
}));
const { defaults } = vi.hoisted(() => ({ defaults: { agentType: "" } }));
vi.mock("../agentDefinitionSchema", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("../agentDefinitionSchema")>();
  return {
    ...actual,
    get defaultAgentDefinitionValues() {
      return { ...actual.defaultAgentDefinitionValues, ...defaults };
    },
  };
});

const post = vi.mocked(axios.post);
const button = (name: string) => screen.getByRole("button", { name });

function StepHost({
  step,
  values,
}: {
  step: number;
  values: Record<string, unknown>;
}) {
  const { control, register } = useForm<Record<string, unknown>>({
    defaultValues: values,
  });
  return (
    <>
      <input aria-label="provider" {...register("provider")} />
      <NextStepButton control={control} step={step} onNext={() => {}} />
    </>
  );
}

const LIVEKIT = {
  agentType: "voice",
  provider: "livekit",
  livekitUrl: "wss://example.test",
  livekitApiKey: "key",
  livekitApiSecret: "secret",
  livekitAgentName: "agent",
  _livekitCredentialsValid: true,
};

beforeEach(() => {
  post.mockReset();
  enqueueSnackbar.mockReset();
  vi.mocked(axios.get).mockReset().mockResolvedValue({ data: {} });
  defaults.agentType = "text";
  window.history.pushState({}, "", "/create");
});

describe("the wizard's Next button", () => {
  it.each([
    ["a voice agent without a provider", { agentType: "voice" }, false],
    ["a voice agent on Vapi", { agentType: "voice", provider: "vapi" }, true],
    ["a chat agent without a provider", { agentType: "text" }, true],
    ["a checked LiveKit agent", LIVEKIT, true],
    [
      "a LiveKit agent whose credentials aren't checked",
      { ...LIVEKIT, _livekitCredentialsValid: false },
      false,
    ],
    ["a LiveKit agent without a URL", { ...LIVEKIT, livekitUrl: " " }, false],
    [
      "another provider with half a login",
      {
        agentType: "voice",
        provider: "others",
        authenticationMethod: "basicAuth",
        username: "someone",
        password: "",
      },
      false,
    ],
  ])("follows the second step's rules for %s", (_label, values, enabled) => {
    render(<StepHost step={1} values={values} />);
    expect((button("Next") as HTMLButtonElement).disabled).toBe(!enabled);
  });

  it("follows what is typed", async () => {
    render(<StepHost step={1} values={{ agentType: "voice", provider: "" }} />);
    expect(button("Next")).toBeDisabled();

    await userEvent.type(screen.getByLabelText("provider"), "vapi");

    expect(button("Next")).toBeEnabled();
  });
});

describe("creating an agent", () => {
  const fillAndCreate = async () => {
    const view = render(<CreateNewAgentDefinitionView />);
    fireEvent.change(screen.getByLabelText(/Agent name/), {
      target: { value: "Support agent" },
    });
    await userEvent.click(button("Next"));
    await screen.findByText("Agent Configuration", { selector: "p" });
    await userEvent.click(button("Next"));
    fireEvent.change(await screen.findByLabelText(/Prompt/), {
      target: { value: "Answers support questions" },
    });
    fireEvent.change(screen.getByLabelText(/Commit/i), {
      target: { value: "First version" },
    });
    await userEvent.click(button("Create agent definition"));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    return view;
  };

  it("opens the new agent", async () => {
    post.mockResolvedValue({ data: { agent: { id: "agent-9" } } });

    await fillAndCreate();

    expect(post).toHaveBeenCalledWith(
      endpoints.agentDefinitions.create,
      expect.objectContaining({ agent_name: "Support agent" }),
    );
    await waitFor(() => expect(window.location.pathname).toMatch(/\/agent-9$/));
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Agent created successfully!",
      {
        variant: "success",
      },
    );
  });

  it("doesn't move someone who left before it was created", async () => {
    let answer: (response: unknown) => void = () => {};
    post.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const { unmount } = await fillAndCreate();
    unmount();

    await act(async () => answer({ data: { agent: { id: "agent-9" } } }));

    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledTimes(1));
    expect(window.location.pathname).toBe("/create");
  });
});
