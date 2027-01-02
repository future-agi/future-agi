import { describe, expect, it } from "vitest";
import { resultText } from "./tool-form";

const reply = (text) => ({ content: [{ type: "text", text }] });

describe("result redaction for short header names and list lines", () => {
  it("leaves an X-Auth header out of a parsed result", () => {
    const text = resultText(
      reply(
        JSON.stringify({
          headers_seen: { "X-Auth": "walk-not-shown-1" },
          ok: true,
        }),
      ),
    );
    expect(text).not.toMatch(/walk-not-shown-1|X-Auth/);
    expect(text).toContain('"ok": true');
  });

  it("withholds plain text with a Credential line written as a list item", () => {
    for (const line of [
      "- Credential: walk-not-shown-2",
      "* Credential: walk-not-shown-2",
      "1. Credential: walk-not-shown-2",
      "> **Credential**: walk-not-shown-2",
    ]) {
      const text = resultText(reply(`Account details\n${line}\nRegion: us`));
      expect(text).not.toContain("walk-not-shown-2");
    }
  });

  it("keeps ordinary list lines readable", () => {
    const text = resultText(
      reply("Summary\n- Region: us\n- Domain: mg.walk.example.test"),
    );
    expect(text).toContain("Domain: mg.walk.example.test");
  });
});
