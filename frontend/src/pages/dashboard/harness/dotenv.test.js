import { describe, expect, it } from "vitest";

import { parseDotEnv } from "./dotenv";

describe("parseDotEnv", () => {
  it("parses common dotenv syntax without exposing or transforming secrets", () => {
    expect(
      parseDotEnv(`
        # provider credentials
        export OPENAI_API_KEY="sk-test=value"
        DATABASE_URL='postgres://db/test'
        REGION=us-east-1 # deployment region
        EMPTY=
      `),
    ).toEqual({
      OPENAI_API_KEY: "sk-test=value",
      DATABASE_URL: "postgres://db/test",
      REGION: "us-east-1",
      EMPTY: "",
    });
  });

  it("ignores comments after quoted values but keeps hashes inside quotes", () => {
    expect(parseDotEnv(`KEY="sk-test"  # dev\nB='x#y' # local`)).toEqual({
      KEY: "sk-test",
      B: "x#y",
    });
  });

  it("preserves multiline values and resumes at the next assignment", () => {
    const text = 'PEM="-----BEGIN-----\r\n  abc  \r\n-----END-----"\r\nB=x';
    expect(parseDotEnv(text)).toEqual({
      PEM: "-----BEGIN-----\n  abc  \n-----END-----",
      B: "x",
    });
  });

  it("does not decode an escaped backslash twice", () => {
    expect(parseDotEnv(String.raw`P="C:\\new"`).P).toBe("C:\\new");
  });

  it("decodes known double-quoted escapes and preserves unknown ones", () => {
    expect(parseDotEnv(String.raw`V="\"x\"\n\r\t\q" # note`).V).toBe(
      '"x"\n\r\t\\q',
    );
  });

  it("keeps a final newline inside quotes", () => {
    expect(parseDotEnv('PEM="-----BEGIN-----\nabc\n-----END-----\n"\nB=x')).toEqual(
      { PEM: "-----BEGIN-----\nabc\n-----END-----\n", B: "x" },
    );
  });

  it("keeps an escaped apostrophe inside a single-quoted value literally", () => {
    const text = [
      String.raw`LABEL='it\'s ready' # note`,
      String.raw`DIR='C:\'`,
      "B=x",
    ].join("\n");
    expect(parseDotEnv(text)).toEqual({
      LABEL: String.raw`it\'s ready`,
      DIR: "C:\\",
      B: "x",
    });
  });

  it("reports the opening line for an unclosed multiline quote", () => {
    // The first line ends in an escaped quote, which is not a closing quote.
    expect(() => parseDotEnv('A=x\nB="first\\"\nsecond')).toThrow(
      "Unclosed double quote on line 2",
    );
  });

  it("rejects non-comment text after a closing quote", () => {
    expect(() => parseDotEnv('V="x" trailing "')).toThrow(
      "Unexpected text after quoted value on line 1",
    );
  });

  it("rejects malformed assignments and binary content", () => {
    expect(() => parseDotEnv("NOT-VALID=value")).toThrow(
      "Invalid environment name",
    );
    expect(() => parseDotEnv('TOKEN="not closed')).toThrow(
      "Unclosed double quote",
    );
    expect(() => parseDotEnv("PNG\u0000binary")).toThrow(
      "Choose a plain text .env file.",
    );
  });

  it("parses lowercase and variant .env keys such as anthropic_key", () => {
    expect(parseDotEnv("anthropic_key=sk-ant-dev\n")).toEqual({
      anthropic_key: "sk-ant-dev",
    });
  });
});
