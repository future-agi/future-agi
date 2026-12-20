import { describe, expect, it } from "vitest";
import { CODE_UPLOAD_COPY } from "src/sections/simulate/environments/codeUpload.constants";
import {
  prepareSourceFolder,
  MAX_UPLOAD_FILES,
  uploadErrorText,
} from "./sourceUpload";

const file = (path, size = 1) => ({
  name: path.split("/").at(-1),
  size,
  webkitRelativePath: path,
});

describe("prepareSourceFolder", () => {
  it("removes the browser folder root and excludes secrets and dependencies", () => {
    const result = prepareSourceFolder([
      file("agent/agent.py", 10),
      file("agent/.env", 20),
      file("agent/.env.example", 30),
      file("agent/node_modules/pkg/index.js", 40),
    ]);

    expect(result.name).toBe("agent");
    expect(result.paths).toEqual(["agent.py", ".env.example"]);
    expect(result.excludedCount).toBe(2);
    expect(result.totalBytes).toBe(40);
  });

  it("reads a dropped folder's paths the same as a picked one", () => {
    const dropped = (path) => ({
      name: path.split("/").at(-1),
      size: 1,
      webkitRelativePath: "",
      path,
    });
    const result = prepareSourceFolder([
      dropped("/agent/main.py"),
      dropped("./agent/tools/search.py"),
      dropped("/agent/.env"),
    ]);

    expect(result.name).toBe("agent");
    expect(result.paths).toEqual(["main.py", "tools/search.py"]);
    expect(result.excludedCount).toBe(1);
  });

  it("rejects a folder containing only excluded files", () => {
    expect(() => prepareSourceFolder([file("agent/.env")])).toThrow(
      "no uploadable source files",
    );
  });

  it("rejects a folder above the runner's file-count limit before uploading", () => {
    const many = Array.from({ length: MAX_UPLOAD_FILES + 1 }, (_, i) =>
      file(`agent/src/f${i}.py`),
    );
    expect(() => prepareSourceFolder(many)).toThrow(
      `at most ${MAX_UPLOAD_FILES}`,
    );
  });

  it("accepts a folder exactly at the file-count limit", () => {
    // The server's DATA_UPLOAD_MAX_NUMBER_FILES.
    expect(MAX_UPLOAD_FILES).toBe(1000);
    const exact = Array.from({ length: MAX_UPLOAD_FILES }, (_, i) =>
      file(`agent/src/f${i}.py`),
    );
    expect(() => prepareSourceFolder(exact)).not.toThrow();
  });

  it("excludes build and dist only at the root level and preserves nested packages", () => {
    const result = prepareSourceFolder([
      file("agent/main.py", 10),
      file("agent/build/output.js", 20),
      file("agent/dist/bundle.js", 30),
      file("agent/pkg/build/helper.py", 40),
      file("agent/pkg/dist/data.py", 50),
    ]);

    expect(result.paths).toEqual([
      "main.py",
      "pkg/build/helper.py",
      "pkg/dist/data.py",
    ]);
    expect(result.excludedCount).toBe(2);
    expect(result.totalBytes).toBe(100);
  });

  it("computes root after filtering excluded files and drops root files named build or dist", () => {
    const result = prepareSourceFolder([
      file(".env", 10),
      file("agent/main.py", 20),
      file("agent/build", 30),
      file("agent/dist", 40),
      file("agent/pkg/build/helper.py", 50),
    ]);

    expect(result.name).toBe("agent");
    expect(result.paths).toEqual(["main.py", "pkg/build/helper.py"]);
    expect(result.excludedCount).toBe(3);
    expect(result.totalBytes).toBe(70);
  });
});

describe("uploadErrorText", () => {
  const otherwise = (error) => error.detail;

  it("shows the server's words when it refuses an archive", () => {
    const refused = {
      statusCode: 400,
      detail: "upload the expanded project folder; archives are not supported",
    };
    expect(uploadErrorText(refused, otherwise)).toBe(
      "upload the expanded project folder; archives are not supported",
    );
  });

  it("names too many files when the server refuses the file count", () => {
    const refused = {
      statusCode: 400,
      code: "source_file_limit_exceeded",
      detail: "uploads support at most 1000 files",
    };
    expect(uploadErrorText(refused, otherwise)).toBe(
      CODE_UPLOAD_COPY.tooManyFiles,
    );
  });
});
