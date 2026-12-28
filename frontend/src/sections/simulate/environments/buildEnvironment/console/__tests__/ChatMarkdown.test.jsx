import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ReactMarkdown from "react-markdown";

import ChatMarkdown from "../ChatMarkdown";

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

  it("renders bold, inline code, flattened inline headings/bullets, and cleans inline LaTeX tokens", () => {
    const text =
      "The test environment and base evaluation suite for **Hinglish Indian Banking and GST Telephony ASR & Entity Extraction** have been built, verified, and sealed. ### What has been built: - **Environment & Acoustic Channel:** Configured for Hinglish (`hi-IN` / `en-IN` code-switching) 8 kHz telephony with ITU-T G.711 $\\mu$-law/A-law codec processing. - **Grading Thresholds:** Entity accuracy ($\\text{WER} \\le 0.10$, $\\text{CER} \\ge 0.00$).";
    const { container } = render(<ChatMarkdown text={text} />);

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

  it("preserves dollar currency and LaTeX literals inside code spans and code fences", () => {
    const text =
      "Refund up to $200 (between $10 and $20, or $5-$10). Code keeps `$\\mu$` intact.\n\n```tex\n$\\text{WER} \\le 0.10$\n```";
    const { container } = render(<ChatMarkdown text={text} />);

    expect(container.textContent).toContain("Refund up to $200");
    expect(container.textContent).toContain("between $10 and $20");
    expect(container.textContent).toContain("$5-$10");
    const codes = Array.from(container.querySelectorAll("code")).map(
      (el) => el.textContent,
    );
    expect(codes[0]).toBe("$\\mu$");
    expect(codes[1]).toContain("$\\text{WER} \\le 0.10$");
  });

  it("never executes scripts or javascript links mixed with markdown and LaTeX", () => {
    const text = `Done ($\\text{WER} \\le 0.10$). <script>alert(1)</script> [run](${SCRIPT_URL})`;
    const { container } = render(<ChatMarkdown text={text} />);

    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("a")).toBeNull();
    expect(container.textContent).toContain("Done (WER ≤ 0.10).");
    expect(screen.getByText("run")).toBeInTheDocument();
  });
});
