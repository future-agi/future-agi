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
