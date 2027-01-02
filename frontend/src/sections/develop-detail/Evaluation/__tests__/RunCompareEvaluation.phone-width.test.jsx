import React from "react";
import { cleanup, render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";

const SM_UP = "@media(min-width:600px)";

// The emotion declarations for `.<class of el><child>` under each media
// query ("base" covers xs), e.g. child ">.MuiBox-root".
function childRulesOf(el, child) {
  const css = [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n");
  const esc = child.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const out = {};
  [...(el?.classList ?? [])]
    .filter((c) => c.startsWith("css-"))
    .forEach((cls) => {
      const re = new RegExp(
        `(@media[^{]*\\{)?\\.${cls}${esc}\\{([^}]*)\\}`,
        "g",
      );
      for (const m of css.matchAll(re)) {
        let media = m[1] ? m[1].slice(0, -1).replace(/\s+/g, "") : "base";
        if (media === "@media(min-width:0px)") media = "base";
        out[media] = out[media] ?? {};
        m[2].split(";").forEach((decl) => {
          const i = decl.indexOf(":");
          if (i > 0)
            out[media][decl.slice(0, i).trim()] = decl.slice(i + 1).trim();
        });
      }
    });
  return out;
}

// The list page's own root is an MUI Box, 35vw wide.
vi.mock("../CompareEvaluationListPage", async () => {
  const { Box } = await import("@mui/material");
  return {
    default: () => (
      <Box data-testid="evaluations-list" sx={{ width: "35vw" }} />
    ),
  };
});
vi.mock("../../Common/EvaluationType/EvaluationTypes", () => ({
  default: () => null,
}));
vi.mock(
  "../../Common/ConfiguredEvaluationType/ConfiguredEvaluationType",
  () => ({ default: () => null }),
);
vi.mock("../../Common/EvaluationConfigure/EvaluationConfigureForm", () => ({
  default: () => null,
}));
vi.mock("src/components/custom-dialog/confirm-dialog", () => ({
  default: () => null,
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useGetJsonColumnSchema: () => ({ data: {} }),
}));

const { default: RunCompareEvaluation } = await import(
  "../RunCompareEvaluation"
);

afterEach(cleanup);

describe("compare datasets run evaluation drawer width on a phone", () => {
  // Right-anchored and as wide as its content: on a phone the paper must be
  // the screen's width, and the 35vw list must fill it rather than sit as a
  // sliver at its right edge.
  it("fills a phone screen with the evaluations list and keeps its width from sm up", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <RunCompareEvaluation open onClose={() => {}} datasetId="ds-1" />
      </QueryClientProvider>,
    );
    const paper = document.querySelector(".MuiDrawer-paper");
    const rules = rulesOf(paper);
    expect(rules.base?.width).toBe("100vw");
    expect(rules[SM_UP]?.width).toBe("auto");
    expect(rules[MD_UP]?.width).toBeUndefined();

    const list = document.querySelector('[data-testid="evaluations-list"]');
    const panes = list.parentElement;
    expect(panes.querySelector(":scope > .MuiBox-root")).toBe(list);
    const listRules = childRulesOf(panes, ">.MuiBox-root");
    expect(listRules.base?.["flex-grow"]).toBe("1");
    expect(listRules[SM_UP]?.["flex-grow"]).toBe("0");
  });
});
