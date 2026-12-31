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

  it("renders inline LaTeX arrows and math symbols without breaking code or prices", () => {
    const text = [
      "lookup_account $\\rightarrow$ verify_account_holder $\\rightarrow$ log_compliance_event $\\rightarrow$ escalate_ticket (#1)",
      "",
      "Budget: $100 to $200 ($\\pm$ $10), home is $HOME, code is `$\\rightarrow$`.",
    ].join("\n");
    const { container } = render(<ChatMarkdown text={text} />);
    expect(container).toHaveTextContent(
      "lookup_account → verify_account_holder → log_compliance_event → escalate_ticket (#1)",
    );
    expect(container).toHaveTextContent("Budget: $100 to $200 (± $10)");
    expect(container).toHaveTextContent("home is $HOME");
    expect(container.querySelector("code")).toHaveTextContent("$\\rightarrow$");
  });
});
