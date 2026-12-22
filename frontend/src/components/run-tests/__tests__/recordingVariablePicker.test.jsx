import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  extractMappedRecordingFields,
  getVoiceEvalColumnsForProvider,
  isCombinedOnlyRecordingProvider,
  usesCombinedOnlyVoiceRecording,
  voiceEvalColumns,
} from "../common";
import CreateSimulationPreviewMode from "src/sections/evals/components/CreateSimulationPreviewMode";

const capturedPickerProps = vi.hoisted(() => ({ latest: null }));
const mockState = vi.hoisted(() => ({
  envDetail: null,
  envRunTests: [],
  testData: null,
  configureEval: null,
  runTestData: null,
  agentDefinitions: [],
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

vi.mock("src/sections/common/EvalPicker", () => ({
  EvalPickerDrawer: (props) => {
    capturedPickerProps.latest = props;
    return <div data-testid="mock-eval-picker-drawer" />;
  },
  serializeEvalConfig: (v) => v,
}));

vi.mock("src/api/simulate-environments/environments", () => ({
  useAddRunEvaluation: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useAddRunTestEval: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useEditAppliedEvaluation: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useEnvironmentRunTest: () => ({
    data: mockState.envRunTests,
    isError: false,
    errorUpdatedAt: 0,
  }),
}));

vi.mock("src/api/simulate-environments/environment", () => ({
  harnessEnvironmentKey: (id) => ["harness-env", id],
  harnessEnvironmentQuery: (id) => ({
    queryKey: ["harness-env", id],
    queryFn: async () => mockState.envDetail,
    initialData: mockState.envDetail,
  }),
}));

vi.mock("src/hooks/useErrorLocalization", () => ({
  useErrorLocalizationAvailable: () => false,
}));

vi.mock("src/hooks/useFeatureLocked", () => ({
  useFeatureLocked: () => ({ locked: false }),
}));

vi.mock("src/hooks/useSimulationAccess", () => ({
  useSimulationAccess: () => ({ canEdit: true }),
}));

vi.mock("src/sections/test-detail/states", () => ({
  useTestDetailStoreShallow: () => ({
    configureEval: mockState.configureEval,
    setConfigureEval: vi.fn(),
  }),
}));

vi.mock("src/sections/test-detail/context/TestDetailContext", () => ({
  useTestDetail: () => ({
    testData: mockState.testData,
  }),
}));

vi.mock("src/sections/test/states", () => ({
  useTestEvaluationStore: () => ({
    openTestEvaluation: true,
    setOpenTestEvaluation: vi.fn(),
  }),
}));

vi.mock("src/sections/test/TestEvaluationPage", () => ({
  default: () => <div data-testid="mock-test-eval-page" />,
}));

vi.mock("src/hooks/use-drawer-stack", () => ({
  coveredDrawerSx: () => ({}),
  useDrawerCovered: () => false,
}));

vi.mock("react-router", async (importOriginal) => {
  const actual = await importOriginal().catch(() => ({}));
  return {
    ...actual,
    useParams: () => ({ testId: "test-1", executionId: "exec-1" }),
    useNavigate: () => vi.fn(),
  };
});

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(async () => ({ data: mockState.testData })),
    post: vi.fn(async () => ({ data: {} })),
  },
  endpoints: {
    agentDefinitions: { list: "/api/agents" },
    runTests: {
      detail: (id) => `/api/run-tests/${id}`,
    },
    simulate: {
      runTest: {
        detail: (id) => `/api/run-tests/${id}`,
        addEvaluation: (id) => `/api/run-tests/${id}/evals`,
        editEvaluation: (id, evalId) => `/api/run-tests/${id}/evals/${evalId}`,
      },
    },
  },
}));

import AddEvaluationDrawer from "src/sections/simulate/environments/workspace/evals/AddEvaluationDrawer";
import TestDetailConfigureEval from "src/sections/test-detail/TestDetailConfigureEval";
import TestEvaluationDrawer from "src/sections/test/TestEvaluationDrawer";

const COMBINED_PROVIDERS = ["bland", "eleven_labs", "twilio"];
const PER_CHANNEL_COLS = [
  "call.assistant_recording",
  "call.customer_recording",
  "call.stereo_recording",
];

function renderWithQuery(ui) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
}

beforeEach(() => {
  capturedPickerProps.latest = null;
  mockState.envDetail = null;
  mockState.envRunTests = [];
  mockState.testData = null;
  mockState.configureEval = null;
  mockState.runTestData = null;
});

describe("provider-aware voice recording variable picker (outbound non-bridge gating)", () => {
  it.each(["bland", "BLAND", "eleven_labs", "elevenlabs", "twilio", "twilio_calls"])(
    "identifies %s as a combined-only recording provider",
    (provider) => {
      expect(isCombinedOnlyRecordingProvider(provider)).toBe(true);
    },
  );

  it.each(COMBINED_PROVIDERS)(
    "hides per-channel columns ONLY for outbound non-bridge %s calls",
    (provider) => {
      expect(
        usesCombinedOnlyVoiceRecording({ provider, inbound: false }),
      ).toBe(true);
      const outboundFields = getVoiceEvalColumnsForProvider({
        provider,
        inbound: false,
      }).map((c) => c.field);
      expect(outboundFields).toContain("call.voice_recording");
      expect(outboundFields).toContain("call.transcript");
      for (const col of PER_CHANNEL_COLS) {
        expect(outboundFields).not.toContain(col);
      }

      // Inbound calls use our system LiveKit engine -> per-channel fields stay visible.
      expect(
        usesCombinedOnlyVoiceRecording({ provider, inbound: true }),
      ).toBe(false);
      expect(
        getVoiceEvalColumnsForProvider({ provider, inbound: true }),
      ).toBe(voiceEvalColumns);

      // Web bridge calls use our system LiveKit engine -> per-channel fields stay visible.
      expect(
        usesCombinedOnlyVoiceRecording({
          provider,
          inbound: false,
          bridge_type: "web_vapi",
        }),
      ).toBe(false);
      expect(
        usesCombinedOnlyVoiceRecording({
          provider,
          inbound: false,
          connection_type: "web_livekit_bridge",
        }),
      ).toBe(false);
      expect(
        usesCombinedOnlyVoiceRecording({
          provider,
          inbound: false,
          is_web_bridge: true,
        }),
      ).toBe(false);

      // Unknown call direction -> keep per-channel fields visible.
      expect(usesCombinedOnlyVoiceRecording({ provider })).toBe(false);
      expect(getVoiceEvalColumnsForProvider({ provider })).toBe(
        voiceEvalColumns,
      );
      expect(getVoiceEvalColumnsForProvider(provider)).toBe(voiceEvalColumns);
    },
  );

  it.each(["vapi", "retell", "livekit", "", null, undefined])(
    "keeps per-channel recording columns for outbound %s",
    (provider) => {
      expect(isCombinedOnlyRecordingProvider(provider)).toBe(false);
      expect(
        usesCombinedOnlyVoiceRecording({ provider, inbound: false }),
      ).toBe(false);
      expect(
        getVoiceEvalColumnsForProvider({ provider, inbound: false }),
      ).toBe(voiceEvalColumns);
    },
  );

  it("preserves already-mapped hidden per-channel fields when editing an eval", () => {
    const mapped = extractMappedRecordingFields({
      audio: "call.assistant_recording",
    });
    const cols = getVoiceEvalColumnsForProvider(
      { provider: "bland", inbound: false },
      { preservedFields: mapped },
    ).map((c) => c.field);
    expect(cols).toContain("call.voice_recording");
    expect(cols).toContain("call.assistant_recording");
    expect(cols).not.toContain("call.customer_recording");
    expect(cols).not.toContain("call.stereo_recording");
  });

  describe("1. CreateSimulationPreviewMode (CreateRunTestPage preview)", () => {
    it.each(COMBINED_PROVIDERS)(
      "keeps per-channel fields for inbound %s and hides them for outbound %s",
      (provider) => {
        const { unmount } = render(
          <CreateSimulationPreviewMode
            previewData={{
              agent_type: "voice",
              agent_definition: {
                agent_name: "Support",
                agent_type: "voice",
                provider,
                inbound: true,
              },
            }}
            variables={[]}
            initialMapping={{}}
          />,
        );
        expect(screen.getByText("call.voice_recording")).toBeInTheDocument();
        expect(screen.getByText("call.assistant_recording")).toBeInTheDocument();
        expect(screen.getByText("call.customer_recording")).toBeInTheDocument();
        expect(screen.getByText("call.stereo_recording")).toBeInTheDocument();
        expect(screen.getByText("call.stereo_recording_url")).toBeInTheDocument();
        unmount();

        render(
          <CreateSimulationPreviewMode
            previewData={{
              agent_type: "voice",
              agent_definition: {
                agent_name: "Support",
                agent_type: "voice",
                provider,
                inbound: false,
                contact_number: "+14155550100",
              },
            }}
            variables={[]}
            initialMapping={{}}
          />,
        );
        expect(screen.getByText("call.voice_recording")).toBeInTheDocument();
        expect(screen.getByText("call.recording_url")).toBeInTheDocument();
        expect(screen.queryByText("call.assistant_recording")).toBeNull();
        expect(screen.queryByText("call.customer_recording")).toBeNull();
        expect(screen.queryByText("call.stereo_recording")).toBeNull();
        expect(screen.queryByText("call.stereo_recording_url")).toBeNull();
      },
    );

    it("still shows an already-mapped hidden per-channel field when editing in CreateSimulationPreviewMode", () => {
      render(
        <CreateSimulationPreviewMode
          previewData={{
            agent_type: "voice",
            agent_definition: {
              agent_name: "Support",
              agent_type: "voice",
              provider: "twilio",
              inbound: false,
              contact_number: "+14155550100",
            },
          }}
          variables={["audio"]}
          initialMapping={{ audio: "call.assistant_recording" }}
        />,
      );
      expect(screen.getByText("call.assistant_recording")).toBeInTheDocument();
      expect(screen.queryByText("call.customer_recording")).toBeNull();
      expect(screen.queryByText("call.stereo_recording")).toBeNull();
    });
  });

  describe("2. AddEvaluationDrawer (environment workspace)", () => {
    it.each(COMBINED_PROVIDERS)(
      "keeps per-channel columns for inbound %s, hides for outbound %s, and keeps when direction is unknown",
      (provider) => {
        mockState.envDetail = {
          overview: {
            agent_type: "voice",
            agent_provider: provider,
            inbound: true,
            run: { run_test_id: "rt-1" },
          },
        };
        const { unmount } = renderWithQuery(
          <AddEvaluationDrawer open env={{ id: "env-1" }} onClose={vi.fn()} />,
        );
        const inboundFields = capturedPickerProps.latest.sourceColumns.map(
          (c) => c.field,
        );
        for (const col of PER_CHANNEL_COLS) {
          expect(inboundFields).toContain(col);
        }
        unmount();

        mockState.envDetail = {
          overview: {
            agent_type: "voice",
            agent_provider: provider,
            inbound: false,
            run: { run_test_id: "rt-1" },
          },
        };
        const { unmount: unmountOut } = renderWithQuery(
          <AddEvaluationDrawer open env={{ id: "env-1" }} onClose={vi.fn()} />,
        );
        const outboundFields = capturedPickerProps.latest.sourceColumns.map(
          (c) => c.field,
        );
        expect(outboundFields).toContain("call.voice_recording");
        for (const col of PER_CHANNEL_COLS) {
          expect(outboundFields).not.toContain(col);
        }
        unmountOut();

        // Unknown direction -> keep visible.
        mockState.envDetail = {
          overview: {
            agent_type: "voice",
            agent_provider: provider,
            run: { run_test_id: "rt-1" },
          },
        };
        renderWithQuery(
          <AddEvaluationDrawer open env={{ id: "env-1" }} onClose={vi.fn()} />,
        );
        const unknownFields = capturedPickerProps.latest.sourceColumns.map(
          (c) => c.field,
        );
        for (const col of PER_CHANNEL_COLS) {
          expect(unknownFields).toContain(col);
        }
      },
    );

    it("preserves already-mapped hidden field when editing an eval in AddEvaluationDrawer", () => {
      mockState.envDetail = {
        overview: {
          agent_type: "voice",
          agent_provider: "bland",
          inbound: false,
          run: { run_test_id: "rt-1" },
        },
      };
      renderWithQuery(
        <AddEvaluationDrawer
          open
          env={{ id: "env-1" }}
          onClose={vi.fn()}
          editingEval={{
            id: "ev-1",
            template_id: "tpl-1",
            name: "Audio quality",
            editable: true,
            config: { mapping: { audio: "call.customer_recording" } },
          }}
        />,
      );
      const fields = capturedPickerProps.latest.sourceColumns.map(
        (c) => c.field,
      );
      expect(fields).toContain("call.customer_recording");
      expect(fields).not.toContain("call.assistant_recording");
      expect(fields).not.toContain("call.stereo_recording");
    });
  });

  describe("3. TestDetailConfigureEval", () => {
    it.each(COMBINED_PROVIDERS)(
      "keeps per-channel columns for inbound %s and hides them for outbound %s",
      (provider) => {
        mockState.configureEval = { id: "ev-1" };
        const inboundData = {
          source_type: "agent_definition",
          agent_definition_detail: {
            agent_type: "voice",
            provider,
            inbound: true,
          },
          simulate_eval_configs_detail: [
            { id: "ev-1", config: { mapping: { text: "call.transcript" } } },
          ],
          scenarios_detail: [],
        };
        mockState.testData = inboundData;
        const clientIn = new QueryClient({
          defaultOptions: { queries: { retry: false } },
        });
        clientIn.setQueryData(["test-runs-detail", "test-1"], {
          data: inboundData,
        });
        const { unmount } = render(
          <QueryClientProvider client={clientIn}>
            <TestDetailConfigureEval />
          </QueryClientProvider>,
        );
        const inboundFields = capturedPickerProps.latest.sourceColumns.map(
          (c) => c.field,
        );
        for (const col of PER_CHANNEL_COLS) {
          expect(inboundFields).toContain(col);
        }
        unmount();

        const outboundData = {
          source_type: "agent_definition",
          agent_definition_detail: {
            agent_type: "voice",
            provider,
            inbound: false,
          },
          simulate_eval_configs_detail: [
            { id: "ev-1", config: { mapping: { text: "call.transcript" } } },
          ],
          scenarios_detail: [],
        };
        mockState.testData = outboundData;
        const clientOut = new QueryClient({
          defaultOptions: { queries: { retry: false } },
        });
        clientOut.setQueryData(["test-runs-detail", "test-1"], {
          data: outboundData,
        });
        render(
          <QueryClientProvider client={clientOut}>
            <TestDetailConfigureEval />
          </QueryClientProvider>,
        );
        const outboundFields = capturedPickerProps.latest.sourceColumns.map(
          (c) => c.field,
        );
        expect(outboundFields).toContain("call.voice_recording");
        for (const col of PER_CHANNEL_COLS) {
          expect(outboundFields).not.toContain(col);
        }
      },
    );

    it("preserves already-mapped hidden field when editing in TestDetailConfigureEval", () => {
      mockState.configureEval = { id: "ev-1" };
      const editData = {
        source_type: "agent_definition",
        agent_definition_detail: {
          agent_type: "voice",
          provider: "eleven_labs",
          inbound: false,
        },
        simulate_eval_configs_detail: [
          {
            id: "ev-1",
            config: { mapping: { audio: "call.stereo_recording" } },
          },
        ],
        scenarios_detail: [],
      };
      mockState.testData = editData;
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      client.setQueryData(["test-runs-detail", "test-1"], { data: editData });
      render(
        <QueryClientProvider client={client}>
          <TestDetailConfigureEval />
        </QueryClientProvider>,
      );
      const fields = capturedPickerProps.latest.sourceColumns.map(
        (c) => c.field,
      );
      expect(fields).toContain("call.stereo_recording");
      expect(fields).not.toContain("call.assistant_recording");
      expect(fields).not.toContain("call.customer_recording");
    });
  });

  describe("4. TestEvaluationDrawer", () => {
    it.each(COMBINED_PROVIDERS)(
      "keeps per-channel columns for inbound %s and hides them for outbound %s",
      (provider) => {
        const client = new QueryClient({
          defaultOptions: { queries: { retry: false } },
        });
        client.setQueryData(["test-runs-detail", "test-1"], {
          data: {
            source_type: "agent_definition",
            agent_definition_detail: {
              agent_type: "voice",
              provider,
              inbound: true,
            },
            scenarios_detail: [],
          },
        });
        const { unmount } = render(
          <QueryClientProvider client={client}>
            <TestEvaluationDrawer
              executionIds={[]}
              onSuccessOfAdditionOfEvals={vi.fn()}
            />
          </QueryClientProvider>,
        );
        const inboundFields = capturedPickerProps.latest.sourceColumns.map(
          (c) => c.field,
        );
        for (const col of PER_CHANNEL_COLS) {
          expect(inboundFields).toContain(col);
        }
        unmount();

        const clientOut = new QueryClient({
          defaultOptions: { queries: { retry: false } },
        });
        clientOut.setQueryData(["test-runs-detail", "test-1"], {
          data: {
            source_type: "agent_definition",
            agent_definition_detail: {
              agent_type: "voice",
              provider,
              inbound: false,
            },
            scenarios_detail: [],
          },
        });
        render(
          <QueryClientProvider client={clientOut}>
            <TestEvaluationDrawer
              executionIds={[]}
              onSuccessOfAdditionOfEvals={vi.fn()}
            />
          </QueryClientProvider>,
        );
        const outboundFields = capturedPickerProps.latest.sourceColumns.map(
          (c) => c.field,
        );
        expect(outboundFields).toContain("call.voice_recording");
        for (const col of PER_CHANNEL_COLS) {
          expect(outboundFields).not.toContain(col);
        }
      },
    );
  });
});
