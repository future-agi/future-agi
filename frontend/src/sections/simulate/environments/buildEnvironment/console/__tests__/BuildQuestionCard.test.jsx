import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  userEvent,
} from "src/utils/test-utils";
import BuildQuestionCard from "../BuildQuestionCard";

const BASE_QUESTION = {
  schema_version: 2,
  source: "build",
  message_id: "msg-1",
  kind: "build_question",
  question_id: "q_0123456789abcdef",
  options: [],
  options_only: false,
  evidence: [],
  warm_until: null,
  parked: false,
  expires_at: null,
};

afterEach(() => {
  vi.useRealTimers();
});

describe("BuildQuestionCard", () => {
  it("renders secret env var using SecretField, calls onAnswerSecret only, clears value after submit, and has no textbox role", async () => {
    const user = userEvent.setup();
    const onAnswer = vi.fn().mockResolvedValue(undefined);
    const onAnswerSecret = vi.fn().mockResolvedValue({ status: "accepted" });
    const onStop = vi.fn();

    render(
      <BuildQuestionCard
        question={{
          ...BASE_QUESTION,
          type: "supply_missing_env_var",
          subject: "AMAP_API_KEY",
          secret: true,
          multi: false,
          evidence: [{ path: "trip_planner/tools.py", line: 18 }],
        }}
        onAnswer={onAnswer}
        onAnswerSecret={onAnswerSecret}
        onStop={onStop}
      />,
    );

    expect(
      screen.getByText("AMAP_API_KEY is needed to run your agent"),
    ).toBeVisible();
    expect(screen.getByText("trip_planner/tools.py:18")).toBeVisible();
    expect(
      screen.getByText(
        "Stored encrypted. Never shown to the build agent or in logs.",
      ),
    ).toBeVisible();

    // Password input has no textbox role (zero free-text box).
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("radio", { name: "Other" })).toBeNull();

    const secretInput = screen.getByLabelText("AMAP_API_KEY");
    expect(secretInput).toHaveAttribute("type", "password");

    const submitBtn = screen.getByRole("button", { name: "Add and continue" });
    expect(submitBtn).toBeDisabled();

    await user.type(secretInput, "sk-super-secret-value-123456");
    expect(submitBtn).toBeEnabled();

    await user.click(submitBtn);
    expect(onAnswerSecret).toHaveBeenCalledTimes(1);
    expect(onAnswerSecret).toHaveBeenCalledWith("sk-super-secret-value-123456");
    expect(onAnswer).not.toHaveBeenCalled();

    // Secret must be cleared from input state after submit.
    expect(secretInput).toHaveValue("");
  });

  it("renders non-secret env var with text field and calls onAnswer only", async () => {
    const user = userEvent.setup();
    const onAnswer = vi.fn().mockResolvedValue(undefined);
    const onAnswerSecret = vi.fn().mockResolvedValue(undefined);

    render(
      <BuildQuestionCard
        question={{
          ...BASE_QUESTION,
          type: "supply_missing_env_var",
          subject: "DEFAULT_REGION",
          secret: false,
          multi: false,
          evidence: [{ path: "agent/config.py", line: 7 }],
        }}
        onAnswer={onAnswer}
        onAnswerSecret={onAnswerSecret}
        onStop={vi.fn()}
      />,
    );

    const input = screen.getByRole("textbox", { name: "DEFAULT_REGION" });
    expect(input).toHaveAttribute("maxLength", "512");
    expect(screen.queryByRole("radio", { name: "Other" })).toBeNull();
    await user.type(input, "us-east-1");
    await user.click(screen.getByRole("button", { name: "Continue" }));

    expect(onAnswer).toHaveBeenCalledWith("us-east-1");
    expect(onAnswerSecret).not.toHaveBeenCalled();
  });

  it("renders choose_entrypoint as radio list with no Other and zero free-text inputs", async () => {
    const user = userEvent.setup();
    const onAnswer = vi.fn().mockResolvedValue(undefined);

    render(
      <BuildQuestionCard
        question={{
          ...BASE_QUESTION,
          type: "choose_entrypoint",
          subject: "entrypoint",
          secret: false,
          multi: false,
          options: ["agent/main.py", "agent/server.py"],
          options_only: true,
        }}
        onAnswer={onAnswer}
        onAnswerSecret={vi.fn()}
        onStop={vi.fn()}
      />,
    );

    expect(screen.getByText("Which file starts your agent?")).toBeVisible();
    const radios = screen.getAllByRole("radio");
    expect(radios).toHaveLength(2);
    expect(screen.queryByRole("radio", { name: "Other" })).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();

    await user.click(screen.getByRole("radio", { name: "agent/server.py" }));
    await user.click(screen.getByRole("button", { name: "Continue" }));

    expect(onAnswer).toHaveBeenCalledWith("agent/server.py");
  });

  it("renders choose_build_override single-select (node_lockfile) and multi-select (python_extras) with zero free-text inputs", async () => {
    const user = userEvent.setup();
    const onAnswer = vi.fn().mockResolvedValue(undefined);

    const { rerender } = render(
      <BuildQuestionCard
        question={{
          ...BASE_QUESTION,
          type: "choose_build_override",
          subject: "node_lockfile",
          secret: false,
          multi: false,
          options: ["use_committed", "ignore_and_resolve"],
          options_only: true,
        }}
        onAnswer={onAnswer}
        onAnswerSecret={vi.fn()}
        onStop={vi.fn()}
      />,
    );

    expect(screen.getByText("package-lock.json is out of date")).toBeVisible();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("radio", { name: "Other" })).toBeNull();

    await user.click(
      screen.getByRole("radio", {
        name: "Install from package.json and ignore the lockfile",
      }),
    );
    await user.click(screen.getByRole("button", { name: "Continue" }));
    expect(onAnswer).toHaveBeenCalledWith("ignore_and_resolve");

    onAnswer.mockClear();
    rerender(
      <BuildQuestionCard
        question={{
          ...BASE_QUESTION,
          type: "choose_build_override",
          subject: "python_extras",
          secret: false,
          multi: true,
          options: ["voice", "dev", "telemetry"],
          options_only: true,
        }}
        onAnswer={onAnswer}
        onAnswerSecret={vi.fn()}
        onStop={vi.fn()}
      />,
    );

    expect(screen.getByText("Include optional dependencies?")).toBeVisible();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.getAllByRole("checkbox")).toHaveLength(3);

    await user.click(screen.getByRole("checkbox", { name: "voice" }));
    await user.click(screen.getByRole("checkbox", { name: "telemetry" }));
    await user.click(screen.getByRole("button", { name: "Continue" }));
    expect(onAnswer).toHaveBeenCalledWith(["voice", "telemetry"]);
  });

  it("renders a live countdown from warm_until and ticks down", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-11T10:00:00Z"));

    render(
      <BuildQuestionCard
        question={{
          ...BASE_QUESTION,
          type: "choose_entrypoint",
          subject: "entrypoint",
          options: ["a.py", "b.py"],
          options_only: true,
          warm_until: "2026-12-11T10:02:05Z",
          parked: false,
        }}
        onAnswer={vi.fn()}
        onAnswerSecret={vi.fn()}
        onStop={vi.fn()}
      />,
    );

    expect(screen.getByText("Action needed")).toBeVisible();
    expect(screen.getByTestId("build-question-countdown")).toHaveTextContent(
      "The build resumes the moment you answer (02:05 left).",
    );

    act(() => {
      vi.advanceTimersByTime(5000);
    });

    expect(screen.getByTestId("build-question-countdown")).toHaveTextContent(
      "The build resumes the moment you answer (02:00 left).",
    );
  });

  it("renders the parked banner with expires_at and calls onStop when Stop build is clicked", () => {
    const onStop = vi.fn();

    render(
      <BuildQuestionCard
        question={{
          ...BASE_QUESTION,
          type: "choose_build_override",
          subject: "python_version",
          options: ["3.11", "3.12", "3.13"],
          options_only: true,
          warm_until: null,
          parked: true,
          expires_at: "2026-12-18T10:10:00Z",
        }}
        onAnswer={vi.fn()}
        onAnswerSecret={vi.fn()}
        onStop={onStop}
      />,
    );

    expect(screen.getByText("Build paused")).toBeVisible();
    const banner = screen.getByTestId("build-question-parked");
    expect(banner).toHaveTextContent(
      "Build paused. Answer any time in the next 7 days; it picks up from where it stopped.",
    );
    expect(banner).toHaveTextContent(/2026/);

    fireEvent.click(screen.getByRole("button", { name: "Stop build" }));
    expect(onStop).toHaveBeenCalledTimes(1);
  });

  it("renders platform-provided copy fields (title, body, helper_text, primary_label) and forces secret-named subjects through SecretField and onAnswerSecret", async () => {
    const user = userEvent.setup();
    const onAnswer = vi.fn().mockResolvedValue(undefined);
    const onAnswerSecret = vi.fn().mockResolvedValue({ status: "accepted" });

    render(
      <BuildQuestionCard
        question={{
          ...BASE_QUESTION,
          type: "supply_missing_env_var",
          subject: "OPENAI_API_KEY",
          secret: false,
          title: "Platform title for OPENAI_API_KEY",
          body: "Platform body pointing to app/client.py:9.",
          helper_text: "Platform encrypted helper text.",
          primary_label: "Continue",
        }}
        onAnswer={onAnswer}
        onAnswerSecret={onAnswerSecret}
        onStop={vi.fn()}
      />,
    );

    expect(screen.getByText("Platform title for OPENAI_API_KEY")).toBeVisible();
    expect(
      screen.getByText("Platform body pointing to app/client.py:9."),
    ).toBeVisible();
    expect(screen.getByText("Platform encrypted helper text.")).toBeVisible();
    expect(screen.queryByRole("textbox")).toBeNull();

    const secretInput = screen.getByLabelText("OPENAI_API_KEY");
    expect(secretInput).toHaveAttribute("type", "password");
    await user.type(secretInput, "sk-forged-false-still-secret");
    await user.click(screen.getByRole("button", { name: "Add and continue" }));

    expect(onAnswerSecret).toHaveBeenCalledWith("sk-forged-false-still-secret");
    expect(onAnswer).not.toHaveBeenCalled();
  });
});
