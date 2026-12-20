import React from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("src/components/iconify", () => ({ default: () => null }));

import CustomPiiRulesField from "./CustomPiiRulesField";
import {
  CUSTOM_PII_PREVIEW_DEBOUNCE_MS,
  MAX_CUSTOM_PII_PREVIEW_LENGTH,
  previewCustomPiiRules,
} from "./customPiiRules";

const rule = (regex, replacement = "<X>", name = "r") => ({
  name,
  regex,
  replacement,
});

describe("previewCustomPiiRules uses the server's ASCII classes", () => {
  it("\\s is Go's whitespace set: no \\v and no Unicode spaces", () => {
    const rules = [rule("ACCT\\s[0-9]{4}", "[ACCT]")];
    expect(
      previewCustomPiiRules(
        "ACCT 1234 ACCT\t5678 ACCT\u000b9999 ACCT\u00a01111",
        rules,
      ).text,
    ).toBe("[ACCT] [ACCT] ACCT\u000b9999 ACCT\u00a01111");
  });

  it("\\S, \\d and \\w stay ASCII, also inside classes", () => {
    expect(previewCustomPiiRules("a\u000bb", [rule("a\\Sb")]).text).toBe("<X>");
    expect(previewCustomPiiRules("x\u00a0y", [rule("x[\\s]y")]).text).toBe(
      "x\u00a0y",
    );
    expect(previewCustomPiiRules("#١٢ #12", [rule("#\\d+")]).text).toBe(
      "#١٢ <X>",
    );
    expect(previewCustomPiiRules("é_9 a_9", [rule("[\\w]_9")]).text).toBe(
      "é_9 <X>",
    );
  });

  it("an escaped backslash before s is a literal backslash", () => {
    expect(previewCustomPiiRules("\\s s", [rule("\\\\s")]).text).toBe("<X> s");
  });
});

describe("previewCustomPiiRules stays responsive", () => {
  it("caps the sample length", () => {
    const long = "a".repeat(MAX_CUSTOM_PII_PREVIEW_LENGTH + 50);
    expect(previewCustomPiiRules(long, []).text).toHaveLength(
      MAX_CUSTOM_PII_PREVIEW_LENGTH,
    );
  });

  it("refuses nested unbounded repetition instead of freezing the tab", () => {
    const started = Date.now();
    const result = previewCustomPiiRules(`${"a".repeat(40)}!`, [
      rule("(a+)+$", "<X>", "nested"),
      rule("(?:a|aa)*b", "<X>", "alternated"),
    ]);
    expect(Date.now() - started).toBeLessThan(500);
    expect(result.invalid).toEqual(["nested", "alternated"]);
  });
});

function Harness() {
  const { control } = useForm({
    defaultValues: {
      piiCustomRules: [rule("\\bEMP-[0-9]{6}\\b", "<EMPLOYEE_ID>", "emp")],
    },
  });
  return <CustomPiiRulesField control={control} errors={{}} />;
}

describe("CustomPiiRulesField preview", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("debounces the preview while typing", () => {
    vi.useFakeTimers();
    render(<Harness />);
    const sample = screen.getByRole("textbox", { name: "Sample text" });
    const preview = screen.getByTestId("custom-pii-preview");
    fireEvent.change(sample, { target: { value: "EMP-123456" } });
    expect(preview).toHaveTextContent(/^$/);
    act(() => {
      vi.advanceTimersByTime(CUSTOM_PII_PREVIEW_DEBOUNCE_MS);
    });
    expect(preview).toHaveTextContent("<EMPLOYEE_ID>");
  });

  it("limits the sample input length", () => {
    render(<Harness />);
    const group = screen.getByRole("group", { name: "Custom masking rules" });
    expect(
      within(group).getByRole("textbox", { name: "Sample text" }),
    ).toHaveAttribute("maxlength", String(MAX_CUSTOM_PII_PREVIEW_LENGTH));
  });
});
