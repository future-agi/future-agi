import { describe, expect, it } from "vitest";

import { sanitizeRichTextHtml } from "../richTextHtml";

describe("sanitizeRichTextHtml", () => {
  it("removes scripts, event attributes, and form controls while retaining text", () => {
    const clean = sanitizeRichTextHtml(
      '<p><strong>Hello</strong> team</p>' +
        '<img src="https://files.example.test/image.png" onloadstart="window.marker=1" onerror="window.marker=2">' +
        "<script>window.marker=3</script>" +
        '<iframe srcdoc="<script>window.marker=4</script>" src="javascript:alert(1)"></iframe>' +
        '<form action="https://collector.invalid"><input name="field"><button>Send</button></form>',
    );
    const parsed = new DOMParser().parseFromString(clean, "text/html");
    expect(parsed.querySelector("strong").textContent).toBe("Hello");
    expect(parsed.querySelector("img").hasAttribute("onerror")).toBe(false);
    expect(parsed.querySelector("img").hasAttribute("onloadstart")).toBe(false);
    expect(parsed.querySelector("script, form, input, button")).toBeNull();
    expect(parsed.querySelector("iframe").hasAttribute("srcdoc")).toBe(false);
    expect(parsed.querySelector("iframe").hasAttribute("src")).toBe(false);
  });

  it("preserves supported HTTPS video embeds without event attributes", () => {
    const clean = sanitizeRichTextHtml(
      '<iframe src="https://www.youtube.com/embed/example" allowfullscreen onload="window.marker=5"></iframe>',
    );
    const parsed = new DOMParser().parseFromString(clean, "text/html");
    expect(parsed.querySelector("iframe").src).toBe(
      "https://www.youtube.com/embed/example",
    );
    expect(parsed.querySelector("iframe").hasAttribute("allowfullscreen")).toBe(
      true,
    );
    expect(parsed.querySelector("iframe").hasAttribute("onload")).toBe(false);
  });

  it("retains ordinary links, lists, and code blocks", () => {
    const clean = sanitizeRichTextHtml(
      '<h2>Example</h2><p><a href="https://docs.example.test/path?a=1&b=2" target="_blank" rel="noopener noreferrer">Read docs</a></p>' +
        "<ul><li>First item</li></ul><ol><li>Second item</li></ol>" +
        '<blockquote>Quoted text</blockquote><pre data-language="javascript">const value = &lt;node&gt;;</pre>',
    );
    const parsed = new DOMParser().parseFromString(clean, "text/html");
    expect(parsed.querySelector("h2").textContent).toBe("Example");
    expect(parsed.querySelector("a").getAttribute("href")).toBe(
      "https://docs.example.test/path?a=1&b=2",
    );
    expect(parsed.querySelector("a").getAttribute("target")).toBe("_blank");
    expect(parsed.querySelector("ul li").textContent).toBe("First item");
    expect(parsed.querySelector("ol li").textContent).toBe("Second item");
    expect(parsed.querySelector("blockquote").textContent).toBe("Quoted text");
    expect(parsed.querySelector("pre").textContent).toBe("const value = <node>;");
  });

  it("returns non-string values unchanged", () => {
    expect(sanitizeRichTextHtml(null)).toBeNull();
    expect(sanitizeRichTextHtml(undefined)).toBeUndefined();
  });
});
