// Score direction toggle in the saved-evals Scoring editor (E731-2):
// toggling between Higher is better and Lower is better sends
// higher_is_better to edit_and_run_user_eval, confirms readback, and
// preserves stored settings without creating a new template version.
import React, { useState } from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";

const unreleased = vi.hoisted(() => ({ shown: true }));
const hidden = vi.hoisted(() => ({ ids: new Set() }));
const auth = vi.hoisted(() => ({ role: "Owner" }));
vi.mock("src/launch/launchSwitch", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    isSurfaceShown: (id) => !hidden.ids.has(id) && actual.isSurfaceShown(id),
    get SHOW_UNRELEASED_PARTS() {
      return unreleased.shown;
    },
  };
});
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ dataset: "ds-1" }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: auth.role }),
}));
const toast = vi.hoisted(() => ({ enqueueSnackbar: vi.fn() }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: toast.enqueueSnackbar,
}));
const http = vi.hoisted(() => ({ put: vi.fn(), get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    default: { ...real.default, put: http.put, get: http.get, post: http.post },
  };
});

import SavedEvalsList from "../SavedEvalsList";
import { endpoints } from "src/utils/axios";

const storedConfig = (extra = {}) => ({
  mapping: { output: "col-output" },
  config: {
    rule_prompt: "Judge {{output}}",
    required_keys: ["output"],
    output: "score",
    pass_threshold: 0.5,
    version_pin: "v1",
  },
  run_config: {
    model: "gpt-4o-mini",
    agent_mode: "agent",
    check_internet: false,
    summary: { type: "concise" },
    pass_threshold: 0.7,
    multi_choice: false,
    error_localizer_enabled: false,
    data_injection: { variables_only: true },
  },
  description: "Flags answers that miss the question",
  reason_column: true,
  ...extra,
});

const listRow = ({ config = storedConfig(), ...extra } = {}) => ({
  id: "e1",
  name: "toxicity",
  eval_type: "llm",
  template_name: "toxicity",
  template_id: "tpl-1",
  owner: "user",
  output_type: "percentage",
  eval_required_keys: ["output"],
  config,
  mapping: config.mapping ?? {},
  params: config.params ?? {},
  model: "gpt-4o-mini",
  error_localizer: false,
  run_config: {
    agent_mode: "agent",
    check_internet: false,
    summary: "concise",
    pass_threshold: 0.7,
    error_localizer_enabled: false,
    data_injection: { variables_only: true },
    knowledge_bases: [],
    tools: {},
    model: "gpt-4o-mini",
    multi_choice: false,
  },
  pinned_version_id: "ver-1",
  is_experiment_default: false,
  version: "v1",
  version_number: 1,
  pinned_version_number: 1,
  latest_version: "v2",
  latest_version_number: 2,
  pass_threshold: 0.7,
  higher_is_better: true,
  ...extra,
});

const LIST_URL = endpoints.develop.eval.getEvalsList("ds-1");
const EDIT_URL = endpoints.develop.eval.editEval("ds-1", "e1");
const server = { rows: [] };

function Session({ evals }) {
  const [client] = useState(
    () => new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  );
  return (
    <QueryClientProvider client={client}>
      <SavedEvalsList evals={evals} allColumns={[]} />
    </QueryClientProvider>
  );
}
Session.propTypes = { evals: PropTypes.array.isRequired };

const openRow = async (user) => {
  await user.click(screen.getAllByText("toxicity")[0]);
  expect(screen.getByText("Variable Mapping")).toBeInTheDocument();
};

const sentBody = () => JSON.parse(JSON.stringify(http.post.mock.calls[0][1]));

const toastsOf = (variant) =>
  toast.enqueueSnackbar.mock.calls.filter(([, o]) => o?.variant === variant);

const SHIPPED = { launch: true, experimentsBasic: false, madeReal: [] };

beforeEach(() => {
  auth.role = "Owner";
  unreleased.shown = true;
  hidden.ids.clear();
  setLaunchOverrideForTest(SHIPPED);
  toast.enqueueSnackbar.mockReset();
  http.put.mockReset().mockResolvedValue({ data: { status: true } });
  http.post.mockReset().mockResolvedValue({
    data: {
      status: true,
      result: "Column evaluation updated and queued for processing",
    },
  });
  server.rows = [];
  http.get.mockReset().mockImplementation((url) =>
    Promise.resolve(
      url === LIST_URL
        ? { data: { status: true, result: { evals: server.rows } } }
        : {
            data: {
              result: {
                versions: [{ version_number: 1 }, { version_number: 2 }],
              },
            },
          },
    ),
  );
});

afterEach(() => {
  setLaunchOverrideForTest(null);
  unreleased.shown = true;
  hidden.ids.clear();
});

describe("Saved eval score direction toggle", () => {
  it("toggling to lower enables Save, posts higher_is_better=false, and confirms readback", async () => {
    const user = userEvent.setup();
    server.rows = [listRow({ higher_is_better: false })];
    render(<Session evals={[listRow()]} />);
    await openRow(user);

    const higher = screen.getByRole("button", { name: "↑ Higher is better" });
    const lower = screen.getByRole("button", { name: "↓ Lower is better" });
    const save = screen.getByRole("button", { name: "Save" });

    expect(higher).toBeEnabled();
    expect(lower).toBeEnabled();
    expect(higher).toHaveAttribute("aria-pressed", "true");
    expect(lower).toHaveAttribute("aria-pressed", "false");
    expect(save).toBeDisabled();

    await user.click(lower);
    expect(lower).toHaveAttribute("aria-pressed", "true");
    expect(higher).toHaveAttribute("aria-pressed", "false");
    expect(save).toBeEnabled();

    await user.click(save);

    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(1));
    expect(http.post.mock.calls[0][0]).toBe(EDIT_URL);
    expect(sentBody()).toEqual({
      config: storedConfig(),
      pinned_version_id: "ver-1",
      error_localizer: false,
      save_as_template: false,
      run: false,
      higher_is_better: false,
    });
    await waitFor(() =>
      expect(toast.enqueueSnackbar).toHaveBeenCalledWith(
        "toxicity: scoring saved (Lower is better · Pass ≤ 0.70)",
        { variant: "success" },
      ),
    );
    expect(http.get).toHaveBeenCalledWith(LIST_URL, {
      params: { eval_type: "user" },
    });
    expect(toastsOf("error")).toEqual([]);
  });

  it("renders a saved lower-is-better eval and toggles back to higher", async () => {
    const user = userEvent.setup();
    const lowerConfig = storedConfig({
      run_config: {
        ...storedConfig().run_config,
        higher_is_better: false,
      },
    });
    const lowerRow = listRow({
      config: lowerConfig,
      higher_is_better: false,
    });
    server.rows = [listRow({ higher_is_better: true })];
    render(<Session evals={[lowerRow]} />);

    expect(screen.getByTestId("saved-eval-definition")).toHaveTextContent(
      "↓ Lower is better · Pass ≤ 0.70 · v1 · pinned",
    );

    await openRow(user);
    const higher = screen.getByRole("button", { name: "↑ Higher is better" });
    const lower = screen.getByRole("button", { name: "↓ Lower is better" });
    expect(lower).toHaveAttribute("aria-pressed", "true");
    expect(higher).toHaveAttribute("aria-pressed", "false");

    await user.click(higher);
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(1));
    expect(sentBody()).toEqual({
      config: lowerConfig,
      pinned_version_id: "ver-1",
      error_localizer: false,
      save_as_template: false,
      run: false,
      higher_is_better: true,
    });
    await waitFor(() =>
      expect(toast.enqueueSnackbar).toHaveBeenCalledWith(
        "toxicity: scoring saved (Higher is better · Pass ≥ 0.70)",
        { variant: "success" },
      ),
    );
  });

  it("toggling direction and updating threshold together sends both fields", async () => {
    const user = userEvent.setup();
    server.rows = [listRow({ higher_is_better: false, pass_threshold: 0.3 })];
    render(<Session evals={[listRow()]} />);
    await openRow(user);

    await user.click(screen.getByRole("button", { name: "↓ Lower is better" }));
    const input = screen.getByLabelText("Pass threshold");
    await user.clear(input);
    await user.type(input, "0.3");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(1));
    expect(sentBody()).toEqual({
      config: storedConfig(),
      pinned_version_id: "ver-1",
      error_localizer: false,
      save_as_template: false,
      run: false,
      higher_is_better: false,
      pass_threshold: 0.3,
    });
    await waitFor(() =>
      expect(toast.enqueueSnackbar).toHaveBeenCalledWith(
        "toxicity: scoring saved (Lower is better · Pass ≤ 0.30)",
        { variant: "success" },
      ),
    );
  });

  it("shows an error when the server does not keep the saved direction", async () => {
    const user = userEvent.setup();
    server.rows = [listRow({ higher_is_better: true })];
    render(<Session evals={[listRow()]} />);
    await openRow(user);

    await user.click(screen.getByRole("button", { name: "↓ Lower is better" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(toast.enqueueSnackbar).toHaveBeenCalledWith(
        "toxicity: the score direction wasn't saved. Runs still use Higher is better.",
        { variant: "error" },
      ),
    );
    expect(toastsOf("success")).toEqual([]);
  });

  it("keeps direction controls disabled for viewers without dataset edit access", async () => {
    auth.role = "Viewer";
    const user = userEvent.setup();
    render(<Session evals={[listRow()]} />);
    await openRow(user);

    expect(
      screen.getByRole("button", { name: "↑ Higher is better" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "↓ Lower is better" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });
});
