import { describe, expect, it } from "vitest";
import {
  getApiErrorData,
  getApiErrorStatus,
  getApiErrorText,
  readJsonBlob,
} from "../apiError";

const jsonBlob = (body: unknown) =>
  new Blob([JSON.stringify(body)], { type: "application/json" });

describe("apiError", () => {
  it("reads the body the app's axios spreads onto the error", () => {
    const error = { error: "refused", details: { a: ["x"] }, statusCode: 400 };

    expect(getApiErrorData(error)).toBe(error);
    expect(getApiErrorStatus(error)).toBe(400);
    expect(getApiErrorText(error, ["error"])).toBe("refused");
  });

  it("reads an error that skipped the interceptor", () => {
    const error = Object.assign(new Error("Request failed"), {
      response: { status: 409, data: { detail: "Already running." } },
    });

    expect(getApiErrorData(error)).toEqual({ detail: "Already running." });
    expect(getApiErrorStatus(error)).toBe(409);
    expect(getApiErrorText(error)).toBe("Already running.");
  });

  it("falls back to the error's own message, then to nothing", () => {
    const bare = Object.assign(new Error("Network Error"), {
      response: { status: 502, data: "<html>Bad gateway</html>" },
    });

    expect(getApiErrorText(bare)).toBe("Network Error");
    expect(getApiErrorText({ statusCode: 500 })).toBe("");
    expect(getApiErrorText(null)).toBe("");
    expect(getApiErrorData(undefined)).toEqual({});
    expect(getApiErrorStatus("boom")).toBeNull();
  });

  it("never treats a Blob as a body", () => {
    const error = { statusCode: 400, response: { data: jsonBlob({}) } };

    expect(getApiErrorData(error)).toBe(error);
  });

  it("reads a JSON object out of a Blob and refuses anything else", async () => {
    expect(await readJsonBlob(jsonBlob({ detail: "No calls." }))).toEqual({
      detail: "No calls.",
    });
    expect(await readJsonBlob(jsonBlob("text"))).toBeNull();
    expect(await readJsonBlob(new Blob(["<html>"]))).toBeNull();
  });
});
