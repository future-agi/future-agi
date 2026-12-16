import React, { useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import ImportFileExtras from "../ImportFileExtras";
import { parseImport } from "../importFile";
import {
  uploadAccepts,
  uploadFormData,
  uploadServerBlock,
} from "../uploadBody";

// Unit contract witnesses only: production still requires both the generated
// server contract and the lead-owned launch claim. This does not claim E2E.
const capabilities = vi.hoisted(() => ({ accepted: true, shown: true }));
vi.mock("src/api/contracts/strictBody", () => ({
  acceptedFields: () => (capabilities.accepted ? ["import_options"] : []),
}));
vi.mock("src/launch/launchSwitch", () => ({
  showUnreleasedParts: () => false,
  isSurfaceShown: () => capabilities.shown,
  launchState: () => ({
    launch: true,
    madeReal: new Set(["dataset.imports.transforms"]),
  }),
}));
vi.mock("src/utils/prototype", () => ({ isPrototypeMode: () => false }));

const text = JSON.stringify([{ id: "007", payload: '{"score":3,"ok":true}' }]);

function Preview() {
  const [flatten, setFlatten] = useState(false);
  const [parseJson, setParseJson] = useState(false);
  const parsed = parseImport(text, "json", { flatten, parseJson });
  return (
    <>
      <ImportFileExtras
        text={text}
        fileName="records.json"
        parsed={parsed}
        flatten={flatten}
        parseJson={parseJson}
        onFlatten={setFlatten}
        onParseJson={setParseJson}
        optionsShown={uploadAccepts("import_options", false)}
      />
      <output data-testid="columns">{JSON.stringify(parsed.columns)}</output>
      <output data-testid="values">{JSON.stringify(parsed.records)}</output>
    </>
  );
}

beforeEach(() => {
  capabilities.accepted = true;
  capabilities.shown = true;
});

describe("upload transforms", () => {
  it("keeps reversible exact previews using the existing switches", () => {
    render(<Preview />);
    expect(screen.getByTestId("columns")).toHaveTextContent('["id","payload"]');
    fireEvent.click(screen.getByLabelText("Read JSON inside text cells"));
    fireEvent.click(screen.getByLabelText("Flatten nested objects"));
    expect(screen.getByTestId("columns").textContent).toBe(
      '["id","payload.score","payload.ok"]',
    );
    expect(screen.getByTestId("values").textContent).toBe(
      '[{"id":"007","payload.score":3,"payload.ok":true}]',
    );
    fireEvent.click(screen.getByLabelText("Flatten nested objects"));
    fireEvent.click(screen.getByLabelText("Read JSON inside text cells"));
    expect(screen.getByTestId("values").textContent).toBe(text);
  });

  it.each([
    [false, false],
    [true, false],
    [false, true],
    [true, true],
  ])(
    "sends exact multipart options for flatten=%s parseJson=%s",
    (flatten, parseJson) => {
      const file = new File([text], "records.json", {
        type: "application/json",
      });
      const body = uploadFormData(
        {
          name: "Records",
          modelType: "GenerativeLLM",
          file,
          flatten,
          parseJson,
        },
        false,
      );
      expect(JSON.parse(body.get("import_options"))).toEqual({
        flatten,
        parse_json: parseJson,
      });
      expect(body.get("file")).toBe(file);
      expect(body.get("new_dataset_name")).toBe("Records");
      expect(uploadServerBlock({ flatten, parseJson }, false)).toBeNull();
    },
  );

  it.each(["accepted", "shown"])(
    "keeps the %s capability boundary intact",
    (key) => {
      capabilities[key] = false;
      render(<Preview />);
      expect(screen.queryByLabelText("Flatten nested objects")).toBeNull();
      expect(screen.queryByLabelText("Read JSON inside text cells")).toBeNull();
      expect(uploadServerBlock({ flatten: true }, false)).toBe(
        "Flatten nested JSON isn't supported: the file is imported as it is. Turn Flatten off to import.",
      );
      const body = uploadFormData(
        {
          name: "Records",
          file: new File([text], "records.json"),
          modelType: "GenerativeLLM",
          flatten: true,
        },
        false,
      );
      expect(body.has("import_options")).toBe(false);
    },
  );
});
