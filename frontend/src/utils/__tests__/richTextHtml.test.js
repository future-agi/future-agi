import { describe, expect, it } from "vitest";

import { parseHtmlToBlocks } from "src/sections/prompt/PromptBox/InputPromptBoxV3";
import { sanitizeRichTextHtml } from "../richTextHtml";

describe("sanitizeRichTextHtml", () => {
  it("removes scripts, event attributes, disallowed iframes, and form controls while retaining text", () => {
    const clean = sanitizeRichTextHtml(
      "<p><strong>Hello</strong> team</p>" +
        '<img src="https://files.example.test/image.png" onloadstart="window.marker=1" onerror="window.marker=2">' +
        "<script>window.marker=3</script>" +
        '<iframe srcdoc="<script>window.marker=4</script>" src="javascript:alert(1)"></iframe>' +
        '<iframe src="https://untrusted.example/embed/123"></iframe>' +
        '<iframe src="https://www.youtube.com/watch?v=123"></iframe>' +
        '<form action="https://collector.invalid"><input name="field"><button>Send</button></form>',
    );
    const parsed = new DOMParser().parseFromString(clean, "text/html");
    expect(parsed.querySelector("strong").textContent).toBe("Hello");
    expect(parsed.querySelector("img").hasAttribute("onerror")).toBe(false);
    expect(parsed.querySelector("img").hasAttribute("onloadstart")).toBe(false);
    expect(parsed.querySelector("script, form, input, button, iframe")).toBeNull();
  });

  it("preserves allowlisted YouTube and Vimeo HTTPS embeds without event attributes", () => {
    const clean = sanitizeRichTextHtml(
      '<iframe src="https://www.youtube.com/embed/example" allowfullscreen onload="window.marker=5"></iframe>' +
        '<iframe src="https://player.vimeo.com/video/123456" frameborder="0"></iframe>',
    );
    const parsed = new DOMParser().parseFromString(clean, "text/html");
    const iframes = Array.from(parsed.querySelectorAll("iframe"));
    expect(iframes).toHaveLength(2);
    expect(iframes[0].src).toBe("https://www.youtube.com/embed/example");
    expect(iframes[0].hasAttribute("allowfullscreen")).toBe(true);
    expect(iframes[0].hasAttribute("onload")).toBe(false);
    expect(iframes[1].src).toBe("https://player.vimeo.com/video/123456");
  });

  it("retains ordinary links, lists, and code blocks and forces rel on target links", () => {
    const clean = sanitizeRichTextHtml(
      '<h2>Example</h2><p><a href="https://docs.example.test/path?a=1&b=2" target="_blank">Read docs</a></p>' +
        "<ul><li>First item</li></ul><ol><li>Second item</li></ol>" +
        '<blockquote>Quoted text</blockquote><pre data-language="javascript">const value = &lt;node&gt;;</pre>',
    );
    const parsed = new DOMParser().parseFromString(clean, "text/html");
    expect(parsed.querySelector("h2").textContent).toBe("Example");
    const link = parsed.querySelector("a");
    expect(link.getAttribute("href")).toBe(
      "https://docs.example.test/path?a=1&b=2",
    );
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel")).toBe("noopener noreferrer");
    expect(parsed.querySelector("ul li").textContent).toBe("First item");
    expect(parsed.querySelector("ol li").textContent).toBe("Second item");
    expect(parsed.querySelector("blockquote").textContent).toBe("Quoted text");
    expect(parsed.querySelector("pre").textContent).toBe("const value = <node>;");
  });

  it("returns non-string values unchanged", () => {
    expect(sanitizeRichTextHtml(null)).toBeNull();
    expect(sanitizeRichTextHtml(undefined)).toBeUndefined();
  });

  it("sanitizes editor HTML before parseHtmlToBlocks builds prompt blocks", () => {
    const blocks = parseHtmlToBlocks(
      "<p><strong>Hello</strong> world</p>" +
        '<img src="https://files.example.test/a.png" onerror="window.marker=1">' +
        "<script>window.marker=2</script>" +
        '<iframe src="https://untrusted.example/frame"></iframe>',
    );
    expect(blocks).toEqual([
      { type: "text", text: "Hello world\n[https://files.example.test/a.png]" },
    ]);
  });
});
