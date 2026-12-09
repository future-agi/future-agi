import React from "react";
import { useForm } from "react-hook-form";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import PromptTemplatesSection from "./PromptTemplatesSection";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("src/pages/dashboard/Develop/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    getActionSource: () => null,
    clearActionSource: vi.fn(),
  }),
}));
vi.mock(
  "src/sections/workbench/createPrompt/Playground/TemplateFormatSelector",
  () => ({ default: () => null }),
);
// The Quill editor's DOM as the real PromptCard renders it while empty.
vi.mock("src/components/PromptCards/PromptCard", () => ({
  default: () => (
    <div className="prompt-editor-card" data-testid="editor-card">
      <div className="ql-container">
        <div className="ql-editor ql-blank" data-testid="editor">
          <p>
            <br />
          </p>
        </div>
      </div>
    </div>
  ),
}));

// On a 390 px phone the User message placeholder ("Enter instructions or
// prompt, use {{ to access variables") takes two lines, but the empty
// editor was one line tall, so the second line was cut in half. Below sm
// the empty editor now grows to every line of its placeholder.

const PHONE = " (max-width:599.95px)";

function Section() {
  const { control, watch, setValue, clearErrors } = useForm({
    defaultValues: {
      config: {
        messages: [
          { id: "s", role: "system", content: [{ type: "text", text: "" }] },
          { id: "u", role: "user", content: [{ type: "text", text: "" }] },
        ],
      },
    },
  });
  return (
    <PromptTemplatesSection
      control={control}
      watch={watch}
      setValue={setValue}
      clearErrors={clearErrors}
      allColumns={[]}
      allInvalidVariables={[]}
      errors={{}}
      onOpenGeneratePromptDrawer={vi.fn()}
      onOpenImprovePromptDrawer={vi.fn()}
    />
  );
}

// The declarations emotion wrote for `selector` under the phone media query
// of the section root's class.
const phoneRule = (root, selector) => {
  const css = [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n");
  const cls = [...root.classList].find((c) => c.startsWith("css-"));
  const media = `@media${PHONE}{`;
  const decls = [];
  let at = css.indexOf(media);
  while (at !== -1) {
    const block = css.slice(at + media.length);
    // Selector whitespace is kept: a descendant space must stay a space.
    const rule = `.${cls}${selector}{`;
    const i = block.indexOf(rule);
    const end = block.indexOf("@media");
    if (i !== -1 && (end === -1 || i < end)) {
      decls.push(block.slice(i + rule.length, block.indexOf("}", i)));
    }
    at = css.indexOf(media, at + 1);
  }
  return Object.fromEntries(
    decls
      .join(";")
      .split(";")
      .filter(Boolean)
      .map((d) => [d.slice(0, d.indexOf(":")), d.slice(d.indexOf(":") + 1)]),
  );
};

describe("User message placeholder on a phone", () => {
  it("is never cut: the empty editor grows to every placeholder line", () => {
    const { getAllByTestId } = render(<Section />);
    const root = getAllByTestId("editor-card")[0].closest(
      "[class*='css-']:not(.MuiStack-root)",
    );
    // The placeholder and the empty first line share one grid cell, so the
    // editor is as tall as the taller of the two.
    expect(
      phoneRule(root, " .prompt-editor-card .ql-editor.ql-blank"),
    ).toMatchObject({ display: "grid" });
    expect(
      phoneRule(root, " .prompt-editor-card .ql-editor.ql-blank::before"),
    ).toMatchObject({ position: "static", "grid-area": "1/1" });
    expect(
      phoneRule(root, " .prompt-editor-card .ql-editor.ql-blank>*"),
    ).toMatchObject({ "grid-area": "1/1" });
  });
});
