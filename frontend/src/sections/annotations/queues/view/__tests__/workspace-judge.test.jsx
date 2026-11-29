import { expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import CreateQueueDrawer from "../../create-queue-drawer";
import QueueSettingsTab from "../queue-settings-tab";
import QueueAgreementTab from "../queue-agreement-tab";
import {
  useCustomEvalConfigList,
  useQueueAgreement,
} from "src/api/annotation-queues/annotation-queues";

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useCustomEvalConfigList: vi.fn(() => ({
    data: [{ id: "judge", name: "Workspace judge" }],
  })),
  useQueueAgreement: vi.fn(),
  useCreateAnnotationQueue: () => ({}),
  useUpdateAnnotationQueue: () => ({}),
  useUpdateAnnotationQueueStatus: () => ({}),
  useArchiveAnnotationQueue: () => ({}),
  useHardDeleteAnnotationQueue: () => ({}),
}));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => ({ user: null }) }));
vi.mock("../../components/annotator-picker", () => ({ default: () => null }));
vi.mock("../../components/label-picker", () => ({ default: () => null }));

it.each(["Create", "Settings"])(
  "%s offers workspace judges without a project",
  (mode) => {
    render(
      mode === "Create" ? (
        <CreateQueueDrawer open onClose={() => {}} />
      ) : (
        <QueueSettingsTab queue={{ id: "q", name: "Queue" }} queueId="q" />
      ),
    );
    fireEvent.mouseDown(screen.getByLabelText("Evaluator (Judge)"));
    expect(
      screen.getByRole("option", { name: "Workspace judge" }),
    ).toBeVisible();
    expect(
      useCustomEvalConfigList.mock.lastCall?.[0]?.projectId,
    ).toBeUndefined();
  },
);

function report(judge) {
  useQueueAgreement.mockReturnValue({
    data: {
      overall_agreement: null,
      labels: {},
      annotator_pairs: [],
      judge_vs_human: judge,
    },
  });
  render(
    <QueueAgreementTab
      queueId="q"
      queue={{ status: "active", custom_eval_config: "judge" }}
    />,
  );
}
it("explains completed item eligibility in active queues", () => {
  report(null);
  expect(screen.getByText(/completed items/i)).toBeVisible();
  expect(
    screen.queryByText(/mark the queue as completed/i),
  ).not.toBeInTheDocument();
});
it("renders negative raw kappa and excluded counts", () => {
  report({
    evaluator_name: "Workspace judge",
    n: 3,
    accuracy: 0,
    kappa: -0.5,
    excluded: { tie: 2 },
    labels: {},
  });
  expect(screen.getByText("-0.500")).toBeVisible();
  expect(screen.getByText("tie: 2")).toBeVisible();
});

it("does not display a cached report for an unlinked queue", () => {
  useQueueAgreement.mockReturnValue({
    data: {
      labels: {},
      annotator_pairs: [],
      judge_vs_human: { evaluator_name: "Old judge", labels: {} },
    },
  });
  render(
    <QueueAgreementTab queueId="q" queue={{ custom_eval_config: null }} />,
  );
  expect(screen.queryByText(/Old judge/)).not.toBeInTheDocument();
  expect(screen.getByText(/link an evaluator/i)).toBeVisible();
});
