import { describe, expect, it } from "vitest";
import { readBlobJson, readBlobText } from "../readBlob";

describe("readBlob utilities", () => {
  it("decodes a JSON object from a Blob", async () => {
    const blob = new Blob([JSON.stringify({ detail: "Expired result." })], {
      type: "application/json",
    });
    await expect(readBlobJson(blob)).resolves.toEqual({
      detail: "Expired result.",
    });
  });

  it("returns null for non-JSON Blobs, JSON scalars/arrays, and non-Blob values", async () => {
    const htmlBlob = new Blob(["<html>Bad Gateway</html>"], {
      type: "text/html",
    });
    const scalarBlob = new Blob([JSON.stringify("just a string")], {
      type: "application/json",
    });
    const arrayBlob = new Blob([JSON.stringify([1, 2, 3])], {
      type: "application/json",
    });

    await expect(readBlobJson(htmlBlob)).resolves.toBeNull();
    await expect(readBlobJson(scalarBlob)).resolves.toBeNull();
    await expect(readBlobJson(arrayBlob)).resolves.toBeNull();
    await expect(readBlobJson(null)).resolves.toBeNull();
    await expect(readBlobJson({ detail: "plain object" })).resolves.toBeNull();
    await expect(readBlobJson("plain string")).resolves.toBeNull();
  });

  it("falls back to FileReader when Blob.text is unavailable", async () => {
    const blob = new Blob(['{"detail":"via reader"}'], {
      type: "application/json",
    });
    Object.defineProperty(blob, "text", { value: undefined });

    await expect(readBlobText(blob)).resolves.toBe('{"detail":"via reader"}');
    await expect(readBlobJson(blob)).resolves.toEqual({
      detail: "via reader",
    });
  });
});
