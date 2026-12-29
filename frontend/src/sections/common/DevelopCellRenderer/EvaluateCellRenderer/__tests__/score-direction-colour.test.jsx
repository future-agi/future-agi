// Score direction colouring on dataset eval result cells (E731-2):
// when higher_is_better is false, low scores tint green and high scores tint
// red, reversing the higher-is-better palette in EvaluateCell and
// CustomCellRender (from both the column definition and the saved-evals cache).
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render } from "@testing-library/react";
import { normalizeEvalResult } from "src/sections/develop-detail/DataTab/common";
import { interpolateColorBasedOnScore } from "src/utils/utils";
import CustomCellRender from "../../CustomCellRender";
import EvaluateCell from "../EvaluateCell";

vi.mock("../../RenderMeta", () => ({ default: () => null }));
vi.mock("../EvaluateArrayCellRenderer", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/develop-detail/states", () => ({
  useCompositeEvalStore: () => vi.fn(),
}));
vi.mock("src/sections/develop-detail/DataTab/common", () => ({
  normalizeEvalResult: vi.fn(),
}));
vi.mock("src/utils/utils", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    interpolateColorBasedOnScore: vi.fn(real.interpolateColorBasedOnScore),
  };
});
vi.mock(
  "src/sections/develop-detail/Common/SingleImageViewer/SingleImageContext",
  () => ({
    useSingleImageViewContext: () => ({ setImageUrl: vi.fn() }),
  }),
);
vi.mock("src/hooks/use-row-hover", () => ({
  useRowHover: () => ({ isRowHovered: false, cellRef: null }),
}));
vi.mock("react-router-dom", () => ({ useNavigate: () => vi.fn() }));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: true }),
}));
vi.mock("src/utils/constants", () => ({
  ORIGIN_OF_COLUMNS: { EXPERIMENT: "experiment" },
}));

/* eslint-disable react/prop-types */
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("src/components/show", () => ({
  ShowComponent: ({ condition, children }) => (condition ? children : null),
}));
vi.mock("src/sections/develop-detail/DataTab/DataGrid/CellChrome", () => ({
  default: ({ children }) => <>{children}</>,
}));
/* eslint-enable react/prop-types */

vi.mock("../../CellRenderers/FloatIntegerCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/DatetimeCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/TextArrayJsonCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/ImageCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/ImagesCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/AudioCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/AnnotationArrayCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/JsonCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/FileCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/PersonaCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/ConversationCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/ChecksCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/TraceItemCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/EnumCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/VideoCellRenderer", () => ({
  default: () => null,
}));
vi.mock("../../CellRenderers/MediaCellRenderer", () => ({
  default: () => null,
  mediaCellKind: () => null,
}));
vi.mock("../../../CellMarkdown", () => ({ default: () => null }));
vi.mock("../../../GenerateDiffText", () => ({ default: () => null }));
vi.mock("../../../EvaluationReasonFallback", () => ({ default: () => null }));

const lastColor = () =>
  vi.mocked(interpolateColorBasedOnScore).mock.results.at(-1)?.value;

const evalCellProps = (value, extra = {}) => ({
  value,
  outputType: "score",
  dataType: "float",
  originType: "evaluation",
  isFutureAgiEval: true,
  cellData: { cell_value: value, status: "pass", value_infos: [] },
  ...extra,
});

const gridCellProps = (value, colExtra = {}) => {
  const colDef = {
    dataType: "float",
    originType: "evaluation",
    col: {
      id: "score-column",
      source_id: "eval-1",
      dataType: "float",
      originType: "evaluation",
      output_type: "score",
      status: "Completed",
      eval_tag: ["futureagi"],
      ...colExtra,
    },
  };
  return {
    value,
    colDef,
    column: { colId: "score-column", colDef },
    data: {
      row_id: "row-1",
      "score-column": { cell_value: value, status: "pass", value_infos: [] },
    },
    node: {},
    versioned: true,
    datasetId: "ds-1",
  };
};

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(cleanup);

describe("EvaluateCell score direction colouring", () => {
  it("reverses the score scale when higherIsBetter is false", () => {
    vi.mocked(normalizeEvalResult).mockReturnValue({ kind: "score", score: 0.1 });
    render(<EvaluateCell {...evalCellProps(0.1, { higherIsBetter: false })} />);
    expect(interpolateColorBasedOnScore).toHaveBeenLastCalledWith(0.1, 1, true);
    expect(lastColor()).toBe("var(--score-green-strong)");

    vi.mocked(normalizeEvalResult).mockReturnValue({ kind: "score", score: 0.9 });
    render(<EvaluateCell {...evalCellProps(0.9, { higherIsBetter: false })} />);
    expect(interpolateColorBasedOnScore).toHaveBeenLastCalledWith(0.9, 1, true);
    expect(lastColor()).toBe("var(--score-red-light)");
  });

  it("keeps the standard scale when higherIsBetter is true", () => {
    vi.mocked(normalizeEvalResult).mockReturnValue({ kind: "score", score: 0.1 });
    render(<EvaluateCell {...evalCellProps(0.1, { higherIsBetter: true })} />);
    expect(interpolateColorBasedOnScore).toHaveBeenLastCalledWith(0.1, 1);
    expect(lastColor()).toBe("var(--score-red-strong)");

    vi.mocked(normalizeEvalResult).mockReturnValue({ kind: "score", score: 0.9 });
    render(<EvaluateCell {...evalCellProps(0.9, { higherIsBetter: true })} />);
    expect(interpolateColorBasedOnScore).toHaveBeenLastCalledWith(0.9, 1);
    expect(lastColor()).toBe("var(--score-green-light)");
  });

  it("reads higher_is_better=false from the dataset saved-evals cache in CustomCellRender", () => {
    const client = new QueryClient();
    client.setQueryData(
      ["develop", "user-eval-list", "ds-1", { eval_type: "user" }],
      {
        data: {
          status: true,
          result: {
            evals: [{ id: "eval-1", eval_type: "llm", higher_is_better: false }],
          },
        },
      },
    );

    vi.mocked(normalizeEvalResult).mockReturnValue({ kind: "score", score: 0.1 });
    render(
      <QueryClientProvider client={client}>
        <CustomCellRender {...gridCellProps(0.1)} />
      </QueryClientProvider>,
    );
    expect(interpolateColorBasedOnScore).toHaveBeenLastCalledWith(0.1, 1, true);
    expect(lastColor()).toBe("var(--score-green-strong)");

    vi.mocked(normalizeEvalResult).mockReturnValue({ kind: "score", score: 0.9 });
    render(
      <QueryClientProvider client={client}>
        <CustomCellRender {...gridCellProps(0.9)} />
      </QueryClientProvider>,
    );
    expect(interpolateColorBasedOnScore).toHaveBeenLastCalledWith(0.9, 1, true);
    expect(lastColor()).toBe("var(--score-red-light)");
  });

  it("reads higher_is_better=false from the column definition in CustomCellRender", () => {
    const client = new QueryClient();
    vi.mocked(normalizeEvalResult).mockReturnValue({ kind: "score", score: 0.1 });
    render(
      <QueryClientProvider client={client}>
        <CustomCellRender {...gridCellProps(0.1, { higher_is_better: false })} />
      </QueryClientProvider>,
    );
    expect(interpolateColorBasedOnScore).toHaveBeenLastCalledWith(0.1, 1, true);
    expect(lastColor()).toBe("var(--score-green-strong)");
  });
});
