import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import EvaluationCellRenderer from "../EvaluationCellRenderer";

vi.mock("../Evaluation/context/WorkbenchEvaluationContext", () => ({
  useWorkbenchEvaluationContext: () => ({ isEvaluationDrawerOpen: false }),
}));

vi.mock("src/sections/develop-detail/states", () => ({
  useCompositeEvalStore: (selector) => selector({ setCompositeEval: vi.fn() }),
}));

describe("EvaluationCellRenderer judge metadata.cost", () => {
  it("passes judge metadata.cost through to RenderMeta and displays it in Prompt > Evaluation cells", () => {
    const params = {
      value: {
        value: "Passed",
        status: "Completed",
        output: "boolean",
        meta: {
          response_time_ms: 340,
          token_count: 128,
          reason: "Response matched rubric",
          cost: {
            prompt_cost: 0.0003,
            completion_cost: 0.0002,
            total_cost: 0.0005,
          },
        },
      },
      column: {
        colDef: {
          originType: "evaluation",
          cellRendererParams: { col: { handleClick: vi.fn(), evalTemplateId: "tpl-1" } },
          headerComponentParams: { col: { template_version: "v1" } },
        },
      },
      colDef: {
        headerComponentParams: { col: { choices_map: {} } },
      },
      node: { rowIndex: 0 },
    };

    render(<EvaluationCellRenderer {...params} />);

    expect(screen.getByText("Passed")).toBeInTheDocument();
    expect(screen.getByText("340 ms")).toBeInTheDocument();
    expect(screen.getByText("128")).toBeInTheDocument();
    expect(screen.getByText("0.0005")).toBeInTheDocument();
  });
});
