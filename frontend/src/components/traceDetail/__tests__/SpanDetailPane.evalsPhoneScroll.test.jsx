import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
import { rulesOf } from "src/utils/__tests__/styleRules";
import { fireEvent, render, screen } from "src/utils/test-utils";
import SpanDetailPane from "../SpanDetailPane";

const SM_UP = "@media(min-width:600px)";
const entry = {
  observation_span: { id: "span-1", trace: "trace-1", name: "Chat completion" },
  eval_scores: [{ eval_name: "Reply check", score: 100 }],
};

function renderPane() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane entry={entry} onClose={() => {}} readOnly />
    </QueryClientProvider>,
  );
  const tabs = screen
    .getByRole("tab", { name: "Evals" })
    .closest(".MuiTabs-root");
  return { shell: tabs.parentElement, body: tabs.nextElementSibling };
}

describe("Span Detail tab scrolling", () => {
  it("lets the drawer scroll the Evals tab on phones only", () => {
    const { shell, body } = renderPane();
    fireEvent.click(screen.getByRole("tab", { name: "Evals" }));
    expect(body).toContainElement(screen.getByTestId("evals-table-scroller"));
    expect.soft(rulesOf(shell).base.height).toBe("auto");
    expect.soft(rulesOf(body).base).toMatchObject({
      overflow: "visible",
      flex: "none",
    });
    expect.soft(rulesOf(shell)[SM_UP]?.height).toBe("100%");
    expect(rulesOf(body)[SM_UP]).toMatchObject({
      overflow: "auto",
      flex: "1",
    });
  });

  it("restores the existing scroll rules when returning to Preview", () => {
    const { shell, body } = renderPane();
    fireEvent.click(screen.getByRole("tab", { name: "Evals" }));
    fireEvent.click(screen.getByRole("tab", { name: "Preview" }));
    expect(rulesOf(shell).base.height).toBe("100%");
    expect(rulesOf(body).base).toMatchObject({
      overflow: "auto",
      flex: "1",
      "scroll-padding-top": "68px",
    });
  });
});
