import { describe, expect, it } from "vitest";
import { cleanExtractedPrompt } from "../promptText";

describe("cleanExtractedPrompt", () => {
  it("cleans the TH-16852 reproduction Python concatenation with _load_skill", () => {
    const raw =
      '"You are a senior Billing & Revenue Operations specialist.\\n"' +
      ' + _load_skill("refund-policy") + ' +
      '"\\nAlways check account status and 90-day credit limits before issuing credits."';

    expect(cleanExtractedPrompt(raw)).toBe(
      "You are a senior Billing & Revenue Operations specialist.\n" +
        "[Skill: refund-policy]\n" +
        "Always check account status and 90-day credit limits before issuing credits.",
    );
  });

  it("cleans multiline AST source segments with adjacent literals and helper calls without outer parens", () => {
    const raw = [
      '"You are a senior Billing & Revenue Operations specialist.\\n"',
      '    "Handle invoices, refunds, and plan changes.\\n"',
      '    + _load_skill("refund-policy")',
      '    + "\\nAlways check account status and 90-day credit limits before issuing credits."',
    ].join("\n");

    expect(cleanExtractedPrompt(raw)).toBe(
      "You are a senior Billing & Revenue Operations specialist.\n" +
        "Handle invoices, refunds, and plan changes.\n" +
        "[Skill: refund-policy]\n" +
        "Always check account status and 90-day credit limits before issuing credits.",
    );
  });

  it("cleans parenthesized adjacent string literals and backslash escapes", () => {
    const raw =
      '(\n' +
      '    "You are \\"Billing\\".\\n"\n' +
      "    '\\t- Verify account status\\n'\n" +
      '    "\\t- Apply policy"\n' +
      ")";

    expect(cleanExtractedPrompt(raw)).toBe(
      'You are "Billing".\n\t- Verify account status\n\t- Apply policy',
    );
  });

  it("cleans pure + string concatenations, raw strings, and triple-quoted literals", () => {
    expect(
      cleanExtractedPrompt("'Line 1.\\n' + \"Line 2.\\n\" + r'Keep \\n raw'"),
    ).toBe("Line 1.\nLine 2.\nKeep \\n raw");

    expect(
      cleanExtractedPrompt('"""Line 1\nLine 2""" + "\\nLine 3"'),
    ).toBe("Line 1\nLine 2\nLine 3");
  });

  it("cleans single quoted literals containing escaped newlines", () => {
    expect(
      cleanExtractedPrompt(
        '"You are a billing specialist.\\nAlways check account status."',
      ),
    ).toBe("You are a billing specialist.\nAlways check account status.");
  });

  it("formats generic helper calls, variable references, join calls, and standalone skill loaders cleanly", () => {
    expect(
      cleanExtractedPrompt(
        'BASE_PROMPT + "\\n" + get_policy("billing") + "\\nBe concise."',
      ),
    ).toBe(
      "[Dynamic: BASE_PROMPT]\n[Dynamic: get_policy(billing)]\nBe concise.",
    );

    expect(
      cleanExtractedPrompt(
        '"\\n\\n".join(["Intro.", _load_skill("refund-policy"), "Outro."])',
      ),
    ).toBe("Intro.\n\n[Skill: refund-policy]\n\nOutro.");

    expect(cleanExtractedPrompt('_load_skill("refund-policy")')).toBe(
      "[Skill: refund-policy]",
    );

    expect(
      cleanExtractedPrompt(
        'f"You are {ROLE}.\\n" + skills.load_skill(name="refund-policy")',
      ),
    ).toBe("You are {ROLE}.\n[Skill: refund-policy]");

    expect(
      cleanExtractedPrompt('"Intro." + _load_skill("refund-policy") + "Outro."'),
    ).toBe("Intro. [Skill: refund-policy] Outro.");
  });

  it("leaves normal prose, markdown, JSON, quotes, and code snippets untouched", () => {
    const cases = [
      "You are a senior Billing & Revenue Operations specialist.\nAlways check account status.",
      '# Role\nYou handle "refunds" + "credits".\n\nUse `status == "open"` + check `amount > 0`.',
      '"Always greet the customer warmly."',
      '"Refund" and "credit" requests both require verification.',
      'Example: "a" + "b" returns "ab".',
      '{"role": "system", "content": "You help customers."}',
      "billing_agent",
      "1 + 2",
      "foo + bar",
      '"Unterminated string\\n + _load_skill("refund-policy")',
      '"\\n".join(["unclosed"',
    ];

    for (const prompt of cases) {
      expect(cleanExtractedPrompt(prompt)).toBe(prompt);
    }
  });

  it("handles long concatenation chains and deeply nested parens safely without stack overflow", () => {
    const longChain = `${'"a" + '.repeat(1500)}"b"`;
    expect(cleanExtractedPrompt(longChain)).toBe(`${"a".repeat(1500)}b`);

    const deeplyNested = `${"(".repeat(200)}"a"${")".repeat(200)}`;
    expect(cleanExtractedPrompt(deeplyNested)).toBe(deeplyNested);
  });

  it("returns null for empty or non-string inputs", () => {
    expect(cleanExtractedPrompt(null)).toBeNull();
    expect(cleanExtractedPrompt(undefined)).toBeNull();
    expect(cleanExtractedPrompt("")).toBeNull();
    expect(cleanExtractedPrompt("   ")).toBeNull();
  });
});
