import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "src/utils/test-utils";

const mockNavigate = vi.hoisted(() => vi.fn());
const mockSnackbar = vi.hoisted(() => vi.fn());
const preflightHarnessJob = vi.hoisted(() => vi.fn());
const createHarnessJob = vi.hoisted(() => vi.fn());

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mockNavigate,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: mockSnackbar,
  useSnackbar: () => ({ enqueueSnackbar: mockSnackbar }),
}));
vi.mock("src/api/harness/harness", async (importOriginal) => ({
  ...(await importOriginal()),
  preflightHarnessJob,
  createHarnessJob,
  harnessIdempotencyKey: () => "idem-1",
}));
vi.mock("src/hooks/use-credit-exhaustion", () => ({
  useCreditExhaustion: () => ({
    exhaustionError: null,
    handleError: () => false,
    handleUpgradeClick: vi.fn(),
    handleDismiss: vi.fn(),
  }),
}));
vi.mock("../../buildDrawer/forms/shared/useBuildSources", () => ({
  default: () => ({ blocked: false, selection: undefined }),
}));
vi.mock("../../store/useEnvironmentsStore", () => ({
  useEnvironmentsStore: () => vi.fn(),
}));

const { default: usePanelBuild } = await import("../usePanelBuild");

const PASS_PREFLIGHT = {
  ready_to_submit: true,
  checks: [{ id: "source", status: "passed", missing: [] }],
  rejected: [],
  credentials: {
    scanned_files: 1,
    detected_connectors: [],
    requirements: [],
    credential_choices: [],
    probe: [],
  },
};

const UNCHECKED_PREFLIGHT = {
  ready_to_submit: false,
  checks: [
    { id: "source", status: "passed", missing: [] },
    {
      id: "credentials_valid",
      status: "failed",
      missing: ["OPENAI_API_KEY"],
      reason_code: "unreachable",
    },
  ],
  rejected: [],
  credentials: {
    scanned_files: 1,
    detected_connectors: [],
    requirements: [
      {
        environment_name: "OPENAI_API_KEY",
        purpose: "api_key",
        required: true,
        status: "configured",
      },
    ],
    credential_choices: [],
    probe: [
      {
        provider: "openai",
        label: "OpenAI",
        aliases: ["OPENAI_API_KEY"],
        ok: false,
        retryable: true,
        reason_code: "unreachable",
        message: "Couldn't reach OpenAI (ConnectTimeout); try again",
      },
    ],
  },
};

const CREATE_REJECTED_422 = {
  response: {
    status: 422,
    data: {
      error: "agent_preflight_failed",
      message: "OpenAI rejected OPENAI_API_KEY",
      preflight_report: {
        checks: [
          {
            id: "credentials_valid",
            status: "failed",
            missing: ["OPENAI_API_KEY"],
          },
        ],
        missing: [],
        invalid: ["OPENAI_API_KEY"],
        rejected: ["OPENAI_API_KEY"],
        error: null,
      },
    },
  },
};

const makeWrapper = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  function Wrapper({ children }) {
    return (
      <BrowserRouter>
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      </BrowserRouter>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
};

const FAILED_HARD_PREFLIGHT = {
  ...UNCHECKED_PREFLIGHT,
  checks: [
    { id: "source", status: "passed", missing: [] },
    {
      id: "credentials_valid",
      status: "failed",
      missing: ["OPENAI_API_KEY"],
      reason_code: "provider_error",
    },
  ],
  credentials: {
    ...UNCHECKED_PREFLIGHT.credentials,
    probe: [
      {
        provider: "openai",
        label: "OpenAI",
        aliases: ["OPENAI_API_KEY"],
        ok: false,
        reason_code: "provider_error",
        message: "OpenAI returned HTTP 404 for OPENAI_API_KEY",
      },
    ],
  },
};

const refuseThenRecheck = async (recheck) => {
  preflightHarnessJob
    .mockResolvedValueOnce(PASS_PREFLIGHT)
    .mockResolvedValueOnce(recheck);
  createHarnessJob
    .mockRejectedValueOnce(CREATE_REJECTED_422)
    .mockResolvedValueOnce({ job: { job_id: "job-2" } });

  const { result } = renderHook(() => usePanelBuild(), {
    wrapper: makeWrapper(),
  });

  await act(async () => {
    await result.current.runPreflight({
      kind: "repo",
      provider: "github",
      value: "acme/agent",
      displayName: "Support",
      envValues: { OPENAI_API_KEY: "sk-bad" },
    });
  });
  await waitFor(() => expect(result.current.readyToSubmit).toBe(true));

  await act(async () => {
    result.current.commitBuild();
  });
  await waitFor(() => expect(result.current.valuesRefusedAtBuild).toBe(true));
  expect(createHarnessJob).toHaveBeenCalledTimes(1);

  await act(async () => {
    result.current.updateValues({ values: { OPENAI_API_KEY: "sk-fixed" } });
  });
  await waitFor(() => expect(preflightHarnessJob).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(result.current.status).toBe("done"));
  return result;
};

describe("usePanelBuild build after a fixed value", () => {
  beforeEach(() => {
    preflightHarnessJob.mockReset();
    createHarnessJob.mockReset();
    mockSnackbar.mockReset();
    mockNavigate.mockReset();
  });

  it("builds when the re-check only left keys that could not be checked", async () => {
    const result = await refuseThenRecheck(UNCHECKED_PREFLIGHT);

    expect(result.current.canCommit).toBe(true);
    await waitFor(() => expect(createHarnessJob).toHaveBeenCalledTimes(2));
  });

  it("does not build when the re-check failed a key for good", async () => {
    const result = await refuseThenRecheck(FAILED_HARD_PREFLIGHT);

    expect(result.current.canCommit).toBe(false);
    expect(result.current.keys.failed).toEqual(["OPENAI_API_KEY"]);
    expect(createHarnessJob).toHaveBeenCalledTimes(1);
  });
});
