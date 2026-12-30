import { describe, expect, it, vi } from "vitest";
// Monaco 0.43's own Monarch compiler and lexer: a rule it would reject or skip
// fails here instead of leaving the editor uncoloured.
import { compile } from "monaco-editor/esm/vs/editor/standalone/common/monarch/monarchCompile.js";
import { MonarchTokenizer } from "monaco-editor/esm/vs/editor/standalone/common/monarch/monarchLexer.js";
import {
  ATQL_LANGUAGE_ID,
  atqlLanguage,
  atqlThemeName,
  registerAtqlLanguage,
} from "./atqlLanguage";

const tokenizer = new MonarchTokenizer(
  null,
  null,
  ATQL_LANGUAGE_ID,
  compile(ATQL_LANGUAGE_ID, atqlLanguage),
  {
    getValue: () => 20_000,
    onDidChangeConfiguration: () => ({ dispose: () => {} }),
  },
);

// [text, token type] pairs, without whitespace and the shared ".sql" postfix.
function tokensOf(text) {
  let state = tokenizer.getInitialState();
  return text.split("\n").flatMap((line) => {
    const { tokens, endState } = tokenizer.tokenize(line, true, state);
    state = endState;
    return tokens
      .map(({ offset, type }, index) => [
        line.slice(offset, tokens[index + 1]?.offset),
        type.replace(/\.sql$/, ""),
      ])
      .filter(([, type]) => type !== "white");
  });
}
const typeOf = (text, part) =>
  tokensOf(text).find(([value]) => value === part)?.[1];

describe("ATQL tokenizer", () => {
  it("highlights the steps, statuses and operators of a trajectory pattern", () => {
    expect(
      tokensOf("WHERE TRAJECTORY 'TOOL(bash, ERROR) >> *{>=3} -> LLM'"),
    ).toEqual([
      ["WHERE", "keyword"],
      ["TRAJECTORY", "keyword.atql"],
      ["'", "string"],
      ["TOOL", "type.trajectory"],
      ["(bash, ", "string"],
      ["ERROR", "keyword.trajectory"],
      [") ", "string"],
      [">>", "operator.trajectory"],
      [" ", "string"],
      ["*", "type.trajectory"],
      ["{>=3}", "operator.trajectory"],
      [" ", "string"],
      ["->", "operator.trajectory"],
      [" ", "string"],
      ["LLM", "type.trajectory"],
      ["'", "string"],
    ]);
  });

  it("leaves a misspelled step kind uncoloured", () => {
    expect(tokensOf("TRAJECTORY 'TOL'")).toEqual([
      ["TRAJECTORY", "keyword.atql"],
      ["'TOL'", "string"],
    ]);
  });

  it("returns to ordinary SQL after the pattern", () => {
    expect(tokensOf("TRAJECTORY 'a' LIMIT 5").slice(-2)).toEqual([
      ["LIMIT", "keyword"],
      ["5", "number"],
    ]);
  });

  it.each(["LLM -> TOOL", "timeout AND TOOL"])(
    "keeps other strings plain: %s",
    (text) => {
      expect(tokensOf(`MATCHES '${text}'`)).toEqual([
        ["MATCHES", "keyword.atql"],
        [`'${text}'`, "string"],
      ]);
    },
  );

  it.each([
    ["SHOW TREE 'x'", ["SHOW", "TREE"]],
    ["DIFF TRAJECTORIES 'x' VS 'y'", ["DIFF", "TRAJECTORIES", "VS"]],
    ["ANALYZE VOICE 'x'", ["ANALYZE", "VOICE"]],
    ["CLUSTER FAILURES K = 5", ["CLUSTER", "FAILURES"]],
    ["cluster spans k = 5", ["cluster", "spans"]],
    ["SIMILAR_TO 'x' TOP 20", ["SIMILAR_TO", "TOP"]],
  ])("marks the ATQL words of %s", (text, words) => {
    for (const word of words) expect(typeOf(text, word)).toBe("keyword.atql");
  });

  it("separates ATQL functions, SQL functions, keywords and names", () => {
    const text =
      "SELECT `name`, count() FROM spans WHERE SEARCH_TEXT('x') AND cost >= 1.5";
    expect(typeOf(text, "SEARCH_TEXT")).toBe("predefined.atql");
    expect(typeOf(text, "count")).toBe("predefined");
    expect(typeOf(text, "AND")).toBe("keyword");
    expect(typeOf(text, "spans")).toBe("identifier");
    expect(typeOf(text, "name")).toBe("identifier");
    expect(typeOf(text, ">=")).toBe("operator");
    expect(typeOf(text, "1.5")).toBe("number");
  });

  it("keeps comments opaque across lines", () => {
    expect(tokensOf("-- SHOW TREE\n/* TRAJECTORY\n'x' */ SELECT")).toEqual([
      ["-- SHOW TREE", "comment"],
      ["/*", "comment.quote"],
      [" TRAJECTORY", "comment"],
      ["'x' ", "comment"],
      ["*/", "comment.quote"],
      ["SELECT", "keyword"],
    ]);
  });
});

describe("ATQL language registration", () => {
  const fakeMonaco = () => {
    const registered = [];
    return {
      languages: {
        getLanguages: () => registered,
        register: vi.fn((language) => registered.push(language)),
        setMonarchTokensProvider: vi.fn(),
        setLanguageConfiguration: vi.fn(),
      },
      editor: { defineTheme: vi.fn() },
    };
  };

  it("registers the language, its tokens and both themes once", () => {
    const monaco = fakeMonaco();
    registerAtqlLanguage(monaco);
    registerAtqlLanguage(monaco);
    expect(monaco.languages.register).toHaveBeenCalledOnce();
    expect(monaco.languages.register).toHaveBeenCalledWith({
      id: "traject-atql",
    });
    expect(monaco.languages.setMonarchTokensProvider).toHaveBeenCalledOnce();
    expect(monaco.languages.setMonarchTokensProvider).toHaveBeenCalledWith(
      "traject-atql",
      atqlLanguage,
    );
    expect(
      monaco.editor.defineTheme.mock.calls.map(([name, { base }]) => [
        name,
        base,
      ]),
    ).toEqual([
      ["traject-atql-light", "vs"],
      ["traject-atql-dark", "vs-dark"],
    ]);
    expect(atqlThemeName("dark")).toBe("traject-atql-dark");
    expect(atqlThemeName("light")).toBe("traject-atql-light");
  });

  it("gives every ATQL token a six-digit hex colour in both themes", () => {
    const monaco = fakeMonaco();
    registerAtqlLanguage(monaco);
    for (const [, { rules }] of monaco.editor.defineTheme.mock.calls) {
      expect(rules.map(({ token }) => token)).toEqual([
        "keyword.atql",
        "predefined.atql",
        "type.trajectory",
        "keyword.trajectory",
        "operator.trajectory",
      ]);
      for (const { foreground } of rules)
        expect(foreground).toMatch(/^[0-9a-f]{6}$/i);
    }
  });
});
