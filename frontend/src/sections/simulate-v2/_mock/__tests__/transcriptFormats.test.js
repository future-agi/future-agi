import { describe, expect, it } from "vitest";
import {
  datasetFromFile,
  guessFormat,
  rowsOfFile,
  transcriptLinesOf,
} from "../transcriptFormats";
import { parseTranscript } from "../evidenceSources";

describe("transcriptFormats", () => {
  it("guesses the format from the name or the first line", () => {
    expect(guessFormat("a.json", "")).toBe("json");
    expect(guessFormat("", "role,text\nuser,hi")).toBe("csv");
    expect(guessFormat("", "Customer: hi")).toBe("text");
  });
  it("reads JSON messages and CSV role/text as caller and agent lines", () => {
    const json = '[{"role":"user","content":"My refund"},{"role":"assistant","content":"Let me check"}]';
    const t = parseTranscript(transcriptLinesOf("json", json), "x.json");
    expect(t.turns.map((x) => x.role)).toEqual(["caller", "agent"]);
    const csv = "role,text\nuser,Where is my order\nagent,On its way";
    expect(parseTranscript(transcriptLinesOf("csv", csv), "x.csv").turns[0].text).toBe("Where is my order");
  });
  it("turns a CSV with a prompt column into a dataset, else null", () => {
    const ds = datasetFromFile("t.csv", rowsOfFile("prompt,expected\nRefund me,Refunded\nCancel,Cancelled"));
    expect(ds.rowCount).toBe(2);
    expect(ds.columns.map((c) => c.role)).toEqual(["prompt", "expected"]);
    expect(datasetFromFile("n.csv", rowsOfFile("a,b\n1,2"))).toBeNull();
  });
});
