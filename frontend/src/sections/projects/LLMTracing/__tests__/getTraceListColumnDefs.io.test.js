import { describe, it, expect } from "vitest";
import { getTraceListColumnDefs } from "../common";

const reply = {
  type: "message",
  content: [{ type: "text", text: "Hello there" }],
};
const request = { model: "m", messages: [{ role: "user", content: "Hi" }] };

describe("getTraceListColumnDefs: input and output text", () => {
  const cell = (id, value) =>
    getTraceListColumnDefs({ id, name: id, isVisible: true }).valueGetter({
      data: { [id]: value },
    });

  it("shows the user message and the reply text", () => {
    expect(cell("input", request)).toBe("Hi");
    expect(cell("output", reply)).toBe("Hello there");
  });

  it("keeps the JSON for other shapes", () => {
    expect(cell("input", reply)).toBe(JSON.stringify(reply));
    expect(cell("output", { a: 1 })).toBe('{"a":1}');
    expect(cell("output", "plain text")).toBe("plain text");
  });
});
