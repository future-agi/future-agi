import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ReactMarkdown from "react-markdown";

import ChatMarkdown from "../ChatMarkdown";
import {
  normalizeBuilderBlocks,
  normalizeLatexInText,
} from "../formatChatMarkdown";

vi.mock("react-markdown", async (importOriginal) => {
  const actual = await importOriginal();
  return { default: vi.fn(actual.default) };
});

// Built at runtime so no source literal starts with the scheme.
const SCRIPT_URL = ["javascript", "alert(1)"].join(":");

describe("ChatMarkdown", () => {
  it("parses again only when the text changes", () => {
    const { rerender } = render(<ChatMarkdown text="First" sx={{ flex: 1 }} />);
    ReactMarkdown.mockClear();

    // A composer keystroke redraws the chat with a new sx object and the same text.
    rerender(<ChatMarkdown text="First" sx={{ flex: 1 }} />);
    expect(ReactMarkdown).not.toHaveBeenCalled();

    rerender(<ChatMarkdown text="Second" sx={{ flex: 1 }} />);
    expect(ReactMarkdown).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Second")).toBeInTheDocument();
  });

  it("renders bare formatting tags with basicHtml and keeps any other HTML as text", () => {
    const text =
      '<b>bold</b> <img src="x" onerror="alert(1)"> <script>alert(1)</script> <front desk>';
    const { container } = render(<ChatMarkdown text={text} basicHtml />);
    expect(container.querySelector("b")).toHaveTextContent("bold");
    expect(container.querySelector("img, script")).toBeNull();
    expect(container).toHaveTextContent(
      '<img src="x" onerror="alert(1)"> <script>alert(1)</script> <front desk>',
    );

    const { container: plain } = render(<ChatMarkdown text="<b>bold</b>" />);
    expect(plain.querySelector("b")).toBeNull();
    expect(plain).toHaveTextContent("<b>bold</b>");
  });

  // The react-markdown mock above passes through to the real component, so
  // these render what users see.
  it("renders a link with another scheme as text", () => {
    const { container } = render(
      <ChatMarkdown text={`[click here](${SCRIPT_URL})`} />,
    );
    // Plain react-markdown would still render an <a> (with its href cleared).
    expect(container.querySelector("a")).toBeNull();
    expect(screen.getByText("click here")).toBeInTheDocument();
  });

  it("opens http links with noopener, noreferrer and nofollow", () => {
    const { container } = render(
      <ChatMarkdown text="[docs](http://docs.example/a)" />,
    );
    const anchors = container.querySelectorAll("a");
    expect(anchors).toHaveLength(1);
    expect(anchors[0]).toHaveAttribute("href", "http://docs.example/a");
    const rel = (anchors[0].getAttribute("rel") || "").split(/\s+/);
    expect(rel).toContain("noopener");
    expect(rel).toContain("noreferrer");
    expect(rel).toContain("nofollow");
  });

  it("keeps default ChatMarkdown untouched for run transcripts and user-written text (P1-5)", () => {
    const transcript =
      "Run cp $SRC_DIR/$FILE and export $MY_VAR=$OTHER or set $A=$B. Also $\\mu$-law and $\\sum_i$ then $x_j$ value_.";
    const { container } = render(<ChatMarkdown text={transcript} />);

    expect(container.textContent).toContain("cp $SRC_DIR/$FILE");
    expect(container.textContent).toContain("export $MY_VAR=$OTHER");
    expect(container.textContent).toContain("set $A=$B");
    expect(container.textContent).toContain("$\\mu$-law");
    expect(container.querySelector("em")).toBeNull();
  });

  it("renders bold, inline code, flattened inline headings/bullets, and cleans inline LaTeX when normalizeBuilderMarkdown is enabled", () => {
    const text =
      "The test environment and base evaluation suite for **Hinglish Indian Banking and GST Telephony ASR & Entity Extraction** have been built, verified, and sealed. ### What has been built: - **Environment & Acoustic Channel:** Configured for Hinglish (`hi-IN` / `en-IN` code-switching) 8 kHz telephony with ITU-T G.711 $\\mu$-law/A-law codec processing. - **Grading Thresholds:** Entity accuracy ($\\text{WER} \\le 0.10$, $\\text{CER} \\ge 0.00$).";
    const { container } = render(
      <ChatMarkdown text={text} normalizeBuilderMarkdown />,
    );

    expect(
      screen.getByRole("heading", { name: "What has been built:" }),
    ).toBeInTheDocument();
    const strongTexts = Array.from(container.querySelectorAll("strong")).map(
      (el) => el.textContent,
    );
    expect(strongTexts).toContain(
      "Hinglish Indian Banking and GST Telephony ASR & Entity Extraction",
    );
    expect(strongTexts).toContain("Environment & Acoustic Channel:");
    expect(strongTexts).toContain("Grading Thresholds:");

    const codeTexts = Array.from(container.querySelectorAll("code")).map(
      (el) => el.textContent,
    );
    expect(codeTexts).toEqual(["hi-IN", "en-IN"]);

    const items = screen.getAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent("ITU-T G.711 μ-law/A-law");
    expect(items[1]).toHaveTextContent("(WER ≤ 0.10, CER ≥ 0.00)");
    expect(container.textContent).not.toMatch(/\*\*|###|\\mu|\\text|\\le|\\ge/);
  });

  it("never rewrites indented fenced code blocks, 4-space code blocks, or multiline inline code spans (P1-2)", () => {
    const indentedFence =
      '1. Plot:\n   ```python\n   plt.xlabel(r"$\\alpha$")\n   export $A_B=$C\n   ```\n2. Step:\n   ```bash\n   echo Done. ## x\n   ```\n3. Next';
    const { container } = render(
      <ChatMarkdown text={indentedFence} normalizeBuilderMarkdown />,
    );

    const codeBlocks = Array.from(container.querySelectorAll("pre code")).map(
      (el) => el.textContent,
    );
    expect(codeBlocks[0]).toContain('plt.xlabel(r"$\\alpha$")');
    expect(codeBlocks[0]).toContain("export $A_B=$C");
    expect(codeBlocks[1]).toContain("echo Done. ## x");
    expect(container.querySelector("h2")).toBeNull();
    expect(screen.getAllByRole("listitem")).toHaveLength(3);

    const fourSpaceAndMultilineCode =
      "    code line with $\\alpha$ and Done. ## heading\n\nUse `a\nb $\\alpha$` here.";
    const { container: c2 } = render(
      <ChatMarkdown text={fourSpaceAndMultilineCode} normalizeBuilderMarkdown />,
    );
    const codes = Array.from(c2.querySelectorAll("code")).map(
      (el) => el.textContent,
    );
    expect(codes[0]).toContain("$\\alpha$");
    expect(codes[0]).toContain("Done. ## heading");
    expect(codes[1]).toContain("$\\alpha$");
  });

  it("formats multi-digit, negative, and non-numeric exponents accurately without corruption (P1-3)", () => {
    const text =
      "Values: $2^{32}$, $e^{-10}$, $x^{10}$, $x^{1/2}$, $x^{2n}$, $x^2$, and $\\sqrt{x}$.";
    const { container } = render(
      <ChatMarkdown text={text} normalizeBuilderMarkdown />,
    );

    expect(container.textContent).toContain("2³²");
    expect(container.textContent).toContain("e⁻¹⁰");
    expect(container.textContent).toContain("x¹⁰");
    expect(container.textContent).toContain("x^(1/2)");
    expect(container.textContent).toContain("x^(2n)");
    expect(container.textContent).toContain("x²");
    expect(container.textContent).toContain("√x");
    expect(container.textContent).not.toContain("}");
  });

  it("preserves unknown LaTeX macros, shell variables, currency, and avoids stray italics from underscores (P1-5, P2-3)", () => {
    const text =
      "Unknown: $\\hat{y}$, $\\mathbb{R}^n$, $O(n \\log n)$. Shell: cp $SRC_DIR/$FILE, export $MY_VAR=$OTHER, set $A=$B. Currency: $200, $10 and $20, $5-$10. Underscores: $\\sum_i$ then $x_j$ value_.";
    const { container } = render(
      <ChatMarkdown text={text} normalizeBuilderMarkdown />,
    );

    expect(container.textContent).toContain("$\\hat{y}$");
    expect(container.textContent).toContain("$\\mathbb{R}^n$");
    expect(container.textContent).toContain("$O(n \\log n)$");
    expect(container.textContent).toContain("cp $SRC_DIR/$FILE");
    expect(container.textContent).toContain("export $MY_VAR=$OTHER");
    expect(container.textContent).toContain("set $A=$B");
    expect(container.textContent).toContain("$200");
    expect(container.textContent).toContain("$10 and $20");
    expect(container.textContent).toContain("$5-$10");
    expect(container.textContent).toContain("∑_i then x_j value_");
    expect(container.querySelector("em")).toBeNull();
  });

  it("never breaks GFM tables, parenthetical hyphens, or prose after inline code (P2-2)", () => {
    const text =
      "| Col A | Col B |\n|---|---|\n| a | b. - **c** |\n\nRange (1-10) - **bold**\n\nRun `make` # Note: - foo";
    const { container } = render(
      <ChatMarkdown text={text} normalizeBuilderMarkdown />,
    );

    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(container.querySelector("ul")).toBeNull();
    expect(container.querySelector("h1, h2, h3")).toBeNull();
    expect(container.textContent).toContain("Range (1-10) - bold");
    expect(container.textContent).toContain("Run make # Note: - foo");
  });

  it("runs in strictly linear time on 32KB+ adversarial backtick and math delimiter inputs (P1-4, P2-4)", () => {
    const backticks = `${"`".repeat(16000)} ${"a".repeat(16000)}`;
    const alternatingBackticks = "`a".repeat(16000);
    const openBrackets = "\\[".repeat(20000);
    const openParens = "\\(".repeat(20000);
    const openSubscripts = "$a_{".repeat(15000);

    const start = performance.now();
    normalizeBuilderBlocks(backticks);
    normalizeBuilderBlocks(alternatingBackticks);
    normalizeLatexInText(openBrackets);
    normalizeLatexInText(openParens);
    normalizeLatexInText(openSubscripts);
    const elapsedMs = performance.now() - start;

    expect(elapsedMs).toBeLessThan(100);
  });

  it("preserves multiline inline code, blockquote fences, escaped dollars, shell vars, and formats \\(\\) / \\[\\] (P2-5)", () => {
    const multilineInline =
      "Use `foo\nbar. ## baz` here and `foo\nbar. - **x** y`.";
    const { container: c1 } = render(
      <ChatMarkdown text={multilineInline} normalizeBuilderMarkdown />,
    );
    expect(c1.querySelector("h2")).toBeNull();
    expect(c1.querySelector("ul")).toBeNull();
    const codes = Array.from(c1.querySelectorAll("code")).map(
      (el) => el.textContent,
    );
    expect(codes[0]).toContain("bar. ## baz");
    expect(codes[1]).toContain("bar. - **x** y");

    const quotedFence = "> ```bash\n> echo Done. ## x\n> ```";
    const { container: c2 } = render(
      <ChatMarkdown text={quotedFence} normalizeBuilderMarkdown />,
    );
    expect(c2.querySelector("h2")).toBeNull();
    expect(c2.querySelector("pre code")).toHaveTextContent("echo Done. ## x");

    const edgeProse =
      "Escaped \\$a_1\\$. Inline \\(\\alpha\\) and \\[\\text{WER} \\le 0.10\\]. Shell: echo $x>$y and PATH=$path_a:$path_b. Score is 5. ## 6";
    const { container: c3 } = render(
      <ChatMarkdown text={edgeProse} normalizeBuilderMarkdown />,
    );
    expect(c3.textContent).toContain("Escaped $a_1$.");
    expect(c3.textContent).toContain("Inline α and WER ≤ 0.10.");
    expect(c3.textContent).toContain("echo $x>$y");
    expect(c3.textContent).toContain("PATH=$path_a:$path_b");
    expect(c3.querySelector("h2")).toBeNull();
  });

  it("handles multiline blockquotes, indented REPL code, quoted fences inside fences, heading stray backticks, and piped multiline code (R3 P2-2)", () => {
    // 1. Multiline blockquote with escaped dollar must not leak literal "> " on line 2.
    const { container: c1 } = render(
      <ChatMarkdown
        text={"> line one \\$x\\$\n> line two"}
        normalizeBuilderMarkdown
      />,
    );
    expect(c1.querySelector("blockquote")?.textContent).toContain("line one $x$");
    expect(c1.querySelector("blockquote")?.textContent).not.toContain("> line two");

    // 2. 4-space indented REPL code starting with >>> stays <pre><code>, never promoted to h2.
    const { container: c2 } = render(
      <ChatMarkdown
        text={'    >>> print("done. ## Results")'}
        normalizeBuilderMarkdown
      />,
    );
    expect(c2.querySelector("h2")).toBeNull();
    expect(c2.querySelector("pre code")).toHaveTextContent(
      '>>> print("done. ## Results")',
    );

    // 3. A quoted fence line inside a non-blockquoted fence must not prematurely close the fence.
    const { container: c3 } = render(
      <ChatMarkdown
        text={"```\n> ```\n> x. ## y\n```"}
        normalizeBuilderMarkdown
      />,
    );
    expect(c3.querySelector("h2")).toBeNull();
    expect(c3.querySelector("pre code")).toHaveTextContent("> x. ## y");

    // 4. Stray backtick on an ATX heading line cannot pair with prose backticks on the next line.
    const { container: c4 } = render(
      <ChatMarkdown
        text={"## Title ` stray\nSome text `code. ## bad` more"}
        normalizeBuilderMarkdown
      />,
    );
    expect(c4.querySelectorAll("h2")).toHaveLength(1);
    expect(c4.querySelector("code")).toHaveTextContent("code. ## bad");

    // 5. Multiline inline code ending a line with a pipe must not be split as a GFM table row.
    const { container: c5 } = render(
      <ChatMarkdown
        text={"Use `foo |\nbar. ## baz` here"}
        normalizeBuilderMarkdown
      />,
    );
    expect(c5.querySelector("h2")).toBeNull();
    expect(c5.querySelector("code")?.textContent).toContain("bar. ## baz");
  });

  it("never turns single-tilde approximations (~5 to ~10) into strikethrough while preserving ~~del~~ (P2-3)", () => {
    const { container } = render(
      <ChatMarkdown text="Latency ~5 ms to ~10 ms; ~~deprecated~~ flow." />,
    );
    expect(container.textContent).toContain("Latency ~5 ms to ~10 ms;");
    const dels = Array.from(container.querySelectorAll("del")).map(
      (el) => el.textContent,
    );
    expect(dels).toEqual(["deprecated"]);
  });

  it("never executes scripts or javascript links mixed with markdown and LaTeX", () => {
    const text = `Done ($\\text{WER} \\le 0.10$). <script>alert(1)</script> [run](${SCRIPT_URL})`;
    const { container } = render(
      <ChatMarkdown text={text} normalizeBuilderMarkdown />,
    );

    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("a")).toBeNull();
    expect(container.textContent).toContain("Done (WER ≤ 0.10).");
    expect(screen.getByText("run")).toBeInTheDocument();
  });
});
