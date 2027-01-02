import { describe, expect, it } from "vitest";
import { parsePasted } from "../pasteRows";
import {
  CREATE,
  SKIP,
  addLabel,
  blockedReason,
  defaultMapping,
  mappedRows,
  mappingSummary,
  mappingProblem,
  schemaRejected,
} from "../pasteMapping";

// IT-R3 G5 P4: paste any sheet.
const COLS = [
  { id: "c-msg", name: "customer_message", role: "input" },
  { id: "c-exp", name: "expected_reply", role: "expected" },
];

const META_HEADERS = [
  "category",
  "tag",
  "tags",
  "intent",
  "topic",
  "label",
  "source",
  "tier",
  "notes",
  "note",
  "priority",
  "language",
  "locale",
  "channel",
];

describe("pasteMapping", () => {
  it("refuses collisions and stale destinations before any mutation", () => {
    expect(
      mappingProblem(["a", "b"], { a: "c-msg", b: "c-msg" }, COLS),
    ).toMatch(/a.*b.*same column/i);
    expect(
      mappingProblem(
        ["a", "b"],
        { a: "metadata.topic", b: "metadata.topic" },
        COLS,
      ),
    ).toMatch(/a.*b.*same/i);
    expect(mappingProblem(["a"], { a: "removed" }, COLS)).toMatch(
      /no longer available/i,
    );
    expect(
      mappingProblem(["customer_message"], { customer_message: CREATE }, COLS),
    ).toMatch(/already exists/i);
    expect(
      mappingProblem(["a", "b"], { a: "c-msg", b: SKIP }, COLS),
    ).toBeNull();
  });

  it.each([
    ["price.usd", "price_usd"],
    ["城市", "姓名"],
    ["City", "city"],
  ])("allows distinct legal created names %s and %s", (a, b) => {
    expect(mappingProblem([a, b], { [a]: CREATE, [b]: CREATE })).toBeNull();
    expect(
      mappingProblem([a], { [a]: CREATE }, [{ id: "existing", name: b }]),
    ).toBeNull();
    expect(
      mappingProblem([a, b], { [a]: "first", [b]: "second" }, [
        { id: "first", name: a },
        { id: "second", name: b },
      ]),
    ).toBeNull();
  });

  it("uses the backend trimmed case-sensitive creation name for collisions", () => {
    expect(
      mappingProblem(["price.usd", " price.usd "], {
        "price.usd": CREATE,
        " price.usd ": CREATE,
      }),
    ).toMatch(/same column/i);
    expect(
      mappingProblem([" 城市 "], { " 城市 ": CREATE }, [
        { id: "existing", name: "城市" },
      ]),
    ).toMatch(/already exists/i);
    expect(
      mappingProblem(["a", "b"], { a: "existing", b: "existing" }, [
        { id: "existing", name: "城市" },
      ]),
    ).toMatch(/same column/i);
  });

  it("keeps existing IDs separate from created-name identity", () => {
    expect(
      mappingProblem(["a", "b"], { a: "new:b", b: CREATE }, [
        { id: "new:b", name: "a" },
      ]),
    ).toBeNull();
  });

  it("maps property-like headers as ordinary own properties", () => {
    const mapping = defaultMapping(["__proto__", "constructor"], []);
    expect(Object.keys(mapping)).toEqual(["__proto__", "constructor"]);
    expect(
      mappedRows([["one", "two"]], ["__proto__", "constructor"], mapping, {
        ["__proto__"]: "a",
        constructor: "b",
      }),
    ).toEqual([{ cells: { a: "one", b: "two" }, metadata: {} }]);
  });
  it.each(META_HEADERS)(
    "creates a column for %s when metadata is unsupported",
    (header) => {
      const mapping = defaultMapping([header], COLS, { allowMetadata: false });
      expect(mapping).toEqual({ [header]: CREATE });
      expect(
        mappedRows([["value"]], [header], mapping, { [header]: "new-column" }),
      ).toEqual([{ cells: { "new-column": "value" }, metadata: {} }]);
    },
  );

  it("reuses matching columns and creates unmatched headers without metadata", () => {
    const headers = ["Category", "category", "Question", "notes"];
    const columns = [...COLS, { id: "c-category", name: "category" }];
    const mapping = defaultMapping(headers, columns, { allowMetadata: false });
    expect(mapping).toEqual({
      Category: "c-category",
      category: CREATE,
      Question: "c-msg",
      notes: CREATE,
    });
    expect(mappingSummary(headers, mapping, columns)).toEqual({
      fills: ["category", "customer_message"],
      metadata: [],
      create: ["category", "notes"],
      skip: [],
    });
  });

  it("keeps metadata defaults when supported", () => {
    expect(defaultMapping(META_HEADERS, COLS, { allowMetadata: true })).toEqual(
      Object.fromEntries(
        META_HEADERS.map((header) => [header, `metadata.${header}`]),
      ),
    );
  });

  it("guesses question / answer / category by meaning", () => {
    const m = defaultMapping(["question", "answer", "category"], COLS);
    expect(m).toEqual({
      question: "c-msg",
      answer: "c-exp",
      category: "metadata.category",
    });
  });

  it("creates every column when nothing matches", () => {
    const headers = ["sku", "colour", "warehouse"];
    const m = defaultMapping(headers, COLS);
    expect(Object.values(m)).toEqual([CREATE, CREATE, CREATE]);
    const s = mappingSummary(headers, m, COLS);
    expect(addLabel(2, s)).toBe("Add 2 rows · 3 new columns");
  });

  it("builds cells and metadata per row", () => {
    const p = parsePasted(
      "question\tanswer\tcategory\nWhere is A-4410?\tTomorrow.\tshipping",
    );
    expect(p.columns).toEqual(["question", "answer", "category"]);
    const m = defaultMapping(p.columns, COLS);
    expect(mappedRows(p.rows, p.columns, m)).toEqual([
      {
        cells: { "c-msg": "Where is A-4410?", "c-exp": "Tomorrow." },
        metadata: { category: "shipping" },
      },
    ]);
  });

  it("never blocks without saying why", () => {
    const s = mappingSummary(["a"], { a: SKIP }, COLS);
    expect(blockedReason({ text: "a\n1", n: 1, summary: s })).toMatch(/Skip/);
    expect(blockedReason({ text: "", n: 0, summary: s })).toBe(
      "Paste rows first",
    );
  });

  it("lets a retry reuse a column this paste already created", () => {
    const refreshed = [{ id: "made", name: "A" }];
    expect(mappingProblem(["A"], { A: CREATE }, refreshed)).toMatch(
      /already exists/i,
    );
    const created = new Map([["A", { name: "A", id: "made" }]]);
    expect(mappingProblem(["A"], { A: CREATE }, refreshed, created)).toBeNull();
  });

  it("checks an empty header under the name the dialog creates", () => {
    expect(
      mappingProblem(["", "column"], { "": CREATE, column: CREATE }),
    ).toMatch(/use the same column/i);
    expect(
      mappingProblem([""], { "": CREATE }, [{ id: "c", name: "column" }]),
    ).toMatch(/already exists/i);
  });

  it("coerces valid boolean strings and native booleans under a reject schema", () => {
    const cols = [
      { id: "c-q", name: "question", data_type: "text" },
      { id: "c-flag", name: "flag", data_type: "boolean" },
    ];
    const schema = {
      enforce: "reject",
      declared: {
        type: "object",
        properties: {
          question: { type: "string" },
          flag: { type: "boolean" },
        },
        required: ["question", "flag"],
      },
    };

    const csvParsed = parsePasted(
      "question,flag\na,true\nb,false\nc, TRUE \nd, False \ne,maybe",
    );
    const csvMapping = defaultMapping(csvParsed.columns, cols);
    const csvRows = mappedRows(csvParsed.rows, csvParsed.columns, csvMapping);
    const csvRejected = schemaRejected(csvRows, cols, schema);
    expect(csvRejected).toHaveLength(1);
    expect(csvRejected[0].index).toBe(4);
    expect(csvRejected[0].issues[0].message).toBe("flag must be true or false");

    const jsonlParsed = parsePasted(
      '{"question":"x","flag":true}\n{"question":"y","flag":false}',
    );
    const jsonlMapping = defaultMapping(jsonlParsed.columns, cols);
    const jsonlRows = mappedRows(
      jsonlParsed.rows,
      jsonlParsed.columns,
      jsonlMapping,
    );
    expect(schemaRejected(jsonlRows, cols, schema)).toEqual([]);

    const nativeRows = [
      { cells: { "c-q": "ok", "c-flag": true }, metadata: {} },
      { cells: { "c-q": "ok", "c-flag": false }, metadata: {} },
    ];
    expect(schemaRejected(nativeRows, cols, schema)).toEqual([]);
  });
});
