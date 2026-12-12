import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import EditRuleDialog from "../edit-rule-dialog";

const { updateRule } = vi.hoisted(() => ({ updateRule: vi.fn() }));
vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useUpdateAutomationRule: () => ({ mutate: updateRule, isPending: false }),
}));
vi.mock("../rule-destination-fields", () => ({
  default: () => null,
  defaultDestination: { destination: "queue", sampling_rate: 100 },
  destinationReady: () => true,
  destinationFromRule: (rule) => ({
    destination: rule.destination || "queue",
    sampling_rate: rule.sampling_rate ?? 100,
  }),
  destinationPayload: (value) => value,
}));
function MockRuleScopePicker({ queue }) {
  return (
    <input
      aria-label="Source project"
      readOnly
      disabled={Boolean(queue?.project) && !queue?.is_default}
      value={queue?.project || ""}
    />
  );
}

MockRuleScopePicker.propTypes = {
  queue: PropTypes.shape({
    project: PropTypes.string,
    is_default: PropTypes.bool,
  }),
};

function MockRuleFilterSection({ queue }) {
  return <span data-testid="filter-project">{queue?.project || "unbound"}</span>;
}

MockRuleFilterSection.propTypes = {
  queue: PropTypes.shape({ project: PropTypes.string }),
};

vi.mock("../create-rule-dialog", () => ({
  RuleScopePicker: MockRuleScopePicker,
  RuleFilterSection: MockRuleFilterSection,
}));

describe("editing project rules through annotation queues", () => {
  it("keeps the project binding even when the destination is a default queue", () => {
    render(
      <EditRuleDialog
        open
        onClose={vi.fn()}
        queueId="queue"
        queue={{ id: "queue", is_default: true }}
        rule={{
          id: "rule",
          name: "Project rule",
          project: "project-a",
          source_type: "trace",
          conditions: { scope: { project_id: "project-a" }, filter: [] },
        }}
      />,
    );
    expect(screen.getByRole("textbox", { name: "Source project" })).toBeDisabled();
    expect(screen.getByRole("textbox", { name: "Source project" })).toHaveValue("project-a");
    expect(screen.getByTestId("filter-project")).toHaveTextContent("project-a");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(updateRule).toHaveBeenCalledWith(
      expect.objectContaining({
        conditions: expect.objectContaining({ scope: expect.objectContaining({ project_id: "project-a" }) }),
      }),
      expect.any(Object),
    );
  });
});
