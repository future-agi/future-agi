/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import TestPlayground from "../TestPlayground";

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { post: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("../../hooks/useEvalVersions", () => ({
  useEvalVersions: () => ({}),
  useSetDefaultVersion: () => ({}),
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
  default: (await import("react")).forwardRef(function DatasetPreview({
    model,
  }) {
    return <output data-testid="source-model">{model || "No model"}</output>;
  }),
}));
vi.mock("../TracingTestMode", async () => ({
  default: (await import("react")).forwardRef(function TracingPreview({
    model,
  }) {
    return <output data-testid="source-model">{model || "No model"}</output>;
  }),
}));
vi.mock("../SimulationTestMode", async () => ({
  default: (await import("react")).forwardRef(function SimulationPreview({
    model,
  }) {
    return <output data-testid="source-model">{model || "No model"}</output>;
  }),
}));

beforeEach(() => {
  vi.clearAllMocks();
  axios.post.mockResolvedValue({
    data: { status: true, result: { output: 1 } },
  });
});

describe("Code playground model suppression", () => {
  it("sends the current decision rubric as a runtime override without mutating the template", async () => {
    const ref = React.createRef();
    const model = "decision/openrouter/openai/gpt-6-luna-decisions";
    const initial = {
      model,
      jev_mapping: { score: { levels: ["Old", "Rubric"] } },
    };
    const next = {
      model,
      output_type: "score",
      jev_mapping: {
        revision: "jev-map-v1",
        question_type: "score",
        score: { levels: ["Incorrect", "Correct"] },
      },
    };
    const view = render(
      <TestPlayground
        ref={ref}
        templateId="eval"
        evalType="llm"
        model={model}
        runConfig={initial}
      />,
    );
    view.rerender(
      <TestPlayground
        ref={ref}
        templateId="eval"
        evalType="llm"
        model={model}
        runConfig={next}
      />,
    );
    await act(async () => ref.current.runTest());
    await waitFor(() => expect(axios.post).toHaveBeenCalled());
    expect(axios.post).toHaveBeenCalledWith(
      endpoints.develop.eval.evalPlayground,
      expect.objectContaining({
        model,
        config: expect.objectContaining({ run_config: next }),
      }),
    );
  });

  it("ignores a stale Jev model when running a Code evaluation", async () => {
    const ref = React.createRef();
    render(
      <TestPlayground
        ref={ref}
        templateId="code"
        evalType="code"
        model="jev-latest"
      />,
    );
    await act(async () => {
      ref.current.runTest();
    });
    await waitFor(() => expect(axios.post).toHaveBeenCalled());
    expect(axios.post).toHaveBeenCalledWith(
      endpoints.develop.eval.evalPlayground,
      expect.objectContaining({
        template_id: "code",
        config: expect.objectContaining({ params: {} }),
      }),
    );
    expect(axios.post.mock.calls[0][1]).not.toHaveProperty("model");
  });

  it.each(["Dataset", "Tracing", "Simulation"])(
    "passes no stale Jev model to %s Code testing",
    async (source) => {
      render(
        <TestPlayground templateId="code" evalType="code" model="jev-latest" />,
      );
      await userEvent.click(screen.getByRole("tab", { name: source }));
      expect(screen.getByTestId("source-model")).toHaveTextContent("No model");
    },
  );

  it("uses the current model on a new test even when inputs have not changed", async () => {
    const ref = React.createRef();
    const view = render(
      <TestPlayground
        ref={ref}
        templateId="eval"
        evalType="llm"
        model="jev-latest"
        instructions="Judge {{input}}"
      />,
    );
    view.rerender(
      <TestPlayground
        ref={ref}
        templateId="eval"
        evalType="llm"
        model="turing_large"
        instructions="Judge {{input}}"
      />,
    );
    await act(async () => {
      ref.current.runTest();
    });
    await waitFor(() => expect(axios.post).toHaveBeenCalled());
    expect(axios.post.mock.calls[0][1].model).toBe("turing_large");
  });
});

describe("Test Evaluation refused by the rate limit", () => {
  const limit =
    "Evaluation rate limit reached. Wait for the usage window to reset before retrying.";

  it("shows the server's 429 message instead of asking for a retry", async () => {
    // The app's axios interceptor rejects with the flattened response body.
    axios.post.mockRejectedValueOnce({
      status: false,
      type: "rate_limit",
      code: "rate_limited",
      detail: limit,
      message: limit,
      error: limit,
      result: limit,
      statusCode: 429,
    });
    const ref = React.createRef();
    const onTestResult = vi.fn();
    render(
      <TestPlayground
        ref={ref}
        templateId="eval"
        evalType="llm"
        model="turing_large"
        onTestResult={onTestResult}
      />,
    );
    await act(async () => {
      ref.current.runTest();
    });
    expect(await screen.findByText(limit)).toBeInTheDocument();
    expect(onTestResult).toHaveBeenCalledWith(false, limit);
    expect(
      screen.queryByText("Failed to run evaluation. Please retry."),
    ).not.toBeInTheDocument();
  });
});

describe("Test Evaluation of code the sandbox refused", () => {
  // The backend's fixed sentences (agentic_eval exceptions.SANDBOX_POLICY_MESSAGES).
  const fileWrite =
    "This code tried to write a file outside its temporary directories, which the code sandbox doesn't allow. Code evals can write only in their own temporary directories, such as /tmp; the rest of the file system is read-only.";
  const fileAccess =
    "This code was denied access to a file. Code evals run as an unprivileged user that can open only the files it is permitted to, and can write only in their own temporary directories, such as /tmp.";
  const network =
    "This code's network call failed: its host could not be reached. Code evals reach only public internet addresses, on the ports this deployment allows (80 and 443 by default).";

  it.each([
    ["file_write", fileWrite],
    ["file_access", fileAccess],
    ["network", network],
  ])(
    "shows the sandbox's %s refusal instead of asking for a retry",
    async (kind, message) => {
      // The app's axios interceptor rejects with the flattened response body.
      axios.post.mockRejectedValueOnce({
        status: false,
        type: "invalid_request_error",
        code: "sandbox_policy_blocked",
        error_code: "sandbox_policy_blocked",
        kind,
        retryable: false,
        detail: message,
        message,
        error: message,
        result: message,
        statusCode: 400,
      });
      const ref = React.createRef();
      const onTestResult = vi.fn();
      render(
        <TestPlayground
          ref={ref}
          templateId="code"
          evalType="code"
          onTestResult={onTestResult}
        />,
      );
      await act(async () => {
        ref.current.runTest();
      });
      expect(await screen.findByText(message)).toBeInTheDocument();
      expect(onTestResult).toHaveBeenCalledWith(false, message);
      expect(
        screen.queryByText("Failed to run evaluation. Please retry."),
      ).not.toBeInTheDocument();
    },
  );
});

describe("Test Evaluation while the code sandbox has no API token", () => {
  const serverMessage =
    "The code executor has no CODE_EXECUTOR_API_TOKEN (or one under 32 characters), so it refuses every code eval. Set the same token, at least 32 characters, on the code-executor service and on every backend service. See INSTALLATION.md, Code evals and the sandbox.";
  const shown =
    "The code sandbox is not ready: its API token is not set. Set the same token, at least 32 characters, on the code-executor service and on every backend service. See INSTALLATION.md, Code evals and the sandbox.";

  it("names the setup cause, links the setup checks and does not ask for a retry", async () => {
    // The eval playground's 400 body, as the axios interceptor flattens it.
    axios.post.mockRejectedValueOnce({
      type: "validation_error",
      code: "invalid",
      message: serverMessage,
      statusCode: 400,
    });
    const ref = React.createRef();
    const onTestResult = vi.fn();
    render(
      <TestPlayground
        ref={ref}
        templateId="code"
        evalType="code"
        onTestResult={onTestResult}
      />,
    );
    await act(async () => {
      ref.current.runTest();
    });
    expect(await screen.findByText(shown)).toBeInTheDocument();
    expect(onTestResult).toHaveBeenCalledWith(false, shown);
    expect(
      screen.getByRole("link", { name: "Open setup checks" }),
    ).toHaveAttribute("href", "/setup");
    expect(screen.queryByText(/Please retry/)).not.toBeInTheDocument();
  });

  it("shows another long refusal the server words for users", async () => {
    const sandbox =
      "The code sandbox could not start a run on this host: nsjail could not create the run's isolated environment (its Linux namespaces). Docker on this host runs with userns-remap, which puts every container inside a remapped user namespace, and code evaluations do not run there. See INSTALLATION.md, Code evals and the sandbox.";
    axios.post.mockRejectedValueOnce({
      type: "validation_error",
      code: "invalid",
      message: sandbox,
      statusCode: 400,
    });
    const ref = React.createRef();
    render(<TestPlayground ref={ref} templateId="code" evalType="code" />);
    await act(async () => {
      ref.current.runTest();
    });
    expect(await screen.findByText(sandbox)).toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "Open setup checks" }),
    ).toBeNull();
  });

  it("keeps the generic line when the server gives nothing usable", async () => {
    axios.post.mockRejectedValueOnce({ statusCode: 500 });
    const ref = React.createRef();
    render(<TestPlayground ref={ref} templateId="code" evalType="code" />);
    await act(async () => {
      ref.current.runTest();
    });
    expect(
      await screen.findByText("Failed to run evaluation. Please retry."),
    ).toBeInTheDocument();
  });
});

describe("Test Evaluation refused because the code sandbox is not ready", () => {
  const legacy =
    "The code executor has no CODE_EXECUTOR_API_TOKEN (or one under 32 characters), so it refuses every code eval.";
  // The token cause in the words the legacy message showed, so the setup
  // checks link follows the refusal too.
  const cause = "The code sandbox is not ready: its API token is not set.";
  const next =
    "Run deploy/setup.sh to check the install, then set the same CODE_EXECUTOR_API_TOKEN, at least 32 characters, on the code-executor service and on every backend service.";

  it("shows the refusal's cause and next step and links the setup checks", async () => {
    // The app's axios interceptor rejects with the flattened response body.
    axios.post.mockRejectedValueOnce({
      status: false,
      type: "invalid_request_error",
      code: "bad_request",
      detail: legacy,
      message: legacy,
      result: legacy,
      error: {
        type: "refusal",
        kind: "setup",
        code: "SANDBOX_NOT_READY",
        cause,
        next,
        retryable: false,
      },
      statusCode: 400,
    });
    const ref = React.createRef();
    const onTestResult = vi.fn();
    render(
      <TestPlayground
        ref={ref}
        templateId="code"
        evalType="code"
        onTestResult={onTestResult}
      />,
    );
    await act(async () => {
      ref.current.runTest();
    });
    expect(await screen.findByText(`${cause} ${next}`)).toBeInTheDocument();
    expect(onTestResult).toHaveBeenCalledWith(false, `${cause} ${next}`);
    expect(
      screen.queryByText("Failed to run evaluation. Please retry."),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Open setup checks" }),
    ).toHaveAttribute("href", "/setup");
  });

  it("shows the same refusal with its retry advice when the server answers 503", async () => {
    axios.post.mockRejectedValueOnce({
      status: false,
      type: "service_unavailable",
      code: "service_unavailable",
      detail: legacy,
      message: legacy,
      result: legacy,
      error: {
        type: "refusal",
        kind: "setup",
        code: "SANDBOX_NOT_READY",
        cause,
        next,
        retryable: false,
      },
      statusCode: 503,
    });
    const ref = React.createRef();
    const onTestResult = vi.fn();
    render(
      <TestPlayground
        ref={ref}
        templateId="code"
        evalType="code"
        onTestResult={onTestResult}
      />,
    );
    await act(async () => {
      ref.current.runTest();
    });
    expect(await screen.findByText(`${cause} ${next}`)).toBeInTheDocument();
    expect(onTestResult).toHaveBeenCalledWith(false, `${cause} ${next}`);
    expect(
      screen.getByRole("link", { name: "Open setup checks" }),
    ).toHaveAttribute("href", "/setup");
  });

  it("keeps the old text for a failure that is not a refusal", async () => {
    axios.post.mockRejectedValueOnce({ message: "network down" });
    const ref = React.createRef();
    render(<TestPlayground ref={ref} templateId="code" evalType="code" />);
    await act(async () => {
      ref.current.runTest();
    });
    expect(
      await screen.findByText("Failed to run evaluation. Please retry."),
    ).toBeInTheDocument();
  });
});
