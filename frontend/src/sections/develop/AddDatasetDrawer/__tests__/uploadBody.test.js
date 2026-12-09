// create:upload-file (L2): dev's strict upload route answered 400 to every
// DSX upload (column_roles + import_options). The body now carries only the
// fields the contract declares; a choice dev cannot honour blocks Import.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import { unknownFields } from "src/api/contracts/strictBody";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import {
  ROLES_NOT_KEPT_LINE,
  UPLOAD_BODY,
  effectiveRoles,
  rolesNoteOf,
  rolesOffered,
  uploadAccepts,
  uploadFormData,
  uploadServerBlock,
} from "../uploadBody";
import { guessRole } from "../importFile";

const file = new File(["question,answer\nq,a\n"], "rows.csv", {
  type: "text/csv",
});

const setUploadLaunch = (...madeReal) =>
  setLaunchOverrideForTest({ showUnreleased: false, launch: true, madeReal });
afterEach(() => setLaunchOverrideForTest(null));

describe("uploadFormData", () => {
  it("real build: only what CreateDatasetFromLocalFileRequest declares", () => {
    setUploadLaunch();
    expect(uploadAccepts("column_roles", false)).toBe(false);
    expect(uploadAccepts("import_options", false)).toBe(false);
    const fd = uploadFormData(
      {
        name: "rows",
        modelType: "GenerativeLLM",
        file,
        roles: { question: "input", answer: "expected" },
        flatten: false,
        parseJson: false,
      },
      false,
    );
    expect([...fd.keys()].sort()).toEqual([
      "file",
      "model_type",
      "new_dataset_name",
    ]);
    expect(unknownFields(fd, UPLOAD_BODY)).toEqual([]);
    expect(fd.get("new_dataset_name")).toBe("rows");
  });

  it("a launch claim enables role selection, validation and multipart roles only", () => {
    setUploadLaunch("dataset.imports.columnRoles");
    const roles = { question: "input", answer: "expected", ticket: "id" };
    expect(rolesOffered(false)).toBe(true);
    expect(effectiveRoles(roles, false)).toEqual(roles);
    expect(rolesNoteOf(false)).toBeNull();
    expect(uploadServerBlock({ roles }, false)).toBeNull();
    expect(uploadServerBlock({ roles: { ...roles, ref: "id" } }, false)).toBe(
      "Choose only one ID column.",
    );
    const fd = uploadFormData(
      { name: "rows", modelType: "GenerativeLLM", file, roles },
      false,
    );
    expect([...fd.keys()].sort()).toEqual([
      "column_roles",
      "file",
      "model_type",
      "new_dataset_name",
    ]);
    expect(JSON.parse(fd.get("column_roles"))).toEqual(roles);
    expect(unknownFields(fd, UPLOAD_BODY)).toEqual([]);
  });

  it("a transform claim sends only the chosen transform options and supplied source", () => {
    setUploadLaunch("dataset.imports.transforms");
    const body = uploadFormData(
      {
        name: "rows",
        modelType: "GenerativeLLM",
        file,
        flatten: true,
        source: "local",
      },
      false,
    );
    expect([...body.keys()].sort()).toEqual([
      "file",
      "import_options",
      "model_type",
      "new_dataset_name",
      "source",
    ]);
    expect(body.get("source")).toBe("local");
    expect(JSON.parse(body.get("import_options"))).toEqual({
      flatten: true,
      parse_json: false,
    });
  });

  it("showing unreleased upload surfaces at launch offers both fields without a claim", () => {
    setLaunchOverrideForTest({
      launch: true,
      madeReal: [],
      showUnreleased: true,
    });
    expect(uploadAccepts("column_roles", false)).toBe(true);
    expect(uploadAccepts("import_options", false)).toBe(true);
  });

  it("hiding unreleased upload surfaces at launch sends neither field without a claim", () => {
    setLaunchOverrideForTest({
      launch: true,
      madeReal: [],
      showUnreleased: false,
    });
    expect(uploadAccepts("column_roles", false)).toBe(false);
    expect(uploadAccepts("import_options", false)).toBe(false);
    const fd = uploadFormData(
      {
        name: "rows",
        modelType: "GenerativeLLM",
        file,
        roles: { question: "input" },
        flatten: true,
        parseJson: true,
      },
      false,
    );
    expect(fd.has("column_roles")).toBe(false);
    expect(fd.has("import_options")).toBe(false);
    expect(unknownFields(fd, UPLOAD_BODY)).toEqual([]);
  });

  it("a non-launch build still offers the declared roles without a claim", () => {
    setLaunchOverrideForTest({ launch: false, madeReal: [] });
    expect(rolesOffered(false)).toBe(true);
  });

  it("prototype mode keeps the DSX fields (its mocks read them)", () => {
    const fd = uploadFormData(
      { name: "rows", modelType: "GenerativeLLM", file, flatten: true },
      true,
    );
    expect(JSON.parse(fd.get("import_options"))).toEqual({
      flatten: true,
      parse_json: false,
    });
    expect(fd.get("column_roles")).toBe("{}");
  });
});

describe("uploadServerBlock", () => {
  const columns = ["question", "answer", "id", "split"];
  const guessed = Object.fromEntries(columns.map((c) => [c, guessRole(c)]));

  it("Input, Expected and Metadata import as plain columns: no block", () => {
    setUploadLaunch();
    expect(
      uploadServerBlock(
        {
          roles: { question: "input", answer: "expected", x: "metadata" },
          columns: ["question", "answer", "x"],
        },
        false,
      ),
    ).toBeNull();
    expect(rolesNoteOf(false)).toBe(ROLES_NOT_KEPT_LINE);
  });

  it("a role dev cannot honour blocks Import, naming the column", () => {
    setUploadLaunch();
    // guessRole puts `id` on Ignore: dev would import it anyway.
    expect(guessed.id).toBe("ignore");
    expect(uploadServerBlock({ roles: guessed, columns }, false)).toBe(
      "The Ignore role isn't supported: every column of the file is imported. Set “id” to Input, Expected or Metadata to import.",
    );
    expect(
      uploadServerBlock(
        { roles: { ...guessed, id: "metadata" }, columns },
        false,
      ),
    ).toBe(
      "The Split role isn't supported: every column of the file is imported. Set “split” to Input, Expected or Metadata to import.",
    );
  });

  it("an import option dev cannot honour blocks Import", () => {
    setUploadLaunch();
    expect(uploadServerBlock({ flatten: true }, false)).toMatch(
      /^Flatten nested JSON isn't supported/,
    );
    expect(uploadServerBlock({ parseJson: true }, false)).toMatch(
      /^Read JSON in text cells isn't supported/,
    );
  });

  it("prototype mode blocks nothing and shows no roles note", () => {
    expect(
      uploadServerBlock({ roles: guessed, columns, flatten: true }, true),
    ).toBeNull();
    expect(rolesNoteOf(true)).toBeNull();
  });
});

describe("role pickers (L2 fix round 1)", () => {
  const SRC = (name) =>
    readFileSync(
      join(dirname(fileURLToPath(import.meta.url)), "..", name),
      "utf8",
    );

  it("a real build offers no role picker and acts on no role", () => {
    setUploadLaunch();
    expect(rolesOffered(false)).toBe(false);
    const guessed = { id: guessRole("id"), question: "input" };
    expect(guessed.id).toBe("ignore");
    // The guessed Ignore on `id` no longer blocks Import: no role is acted on.
    expect(effectiveRoles(guessed, false)).toEqual({});
    expect(
      uploadServerBlock(
        { roles: effectiveRoles(guessed, false), columns: ["id", "question"] },
        false,
      ),
    ).toBeNull();
  });

  it("prototype mode keeps the pickers and the roles", () => {
    expect(rolesOffered(true)).toBe(true);
    const roles = { id: "ignore" };
    expect(effectiveRoles(roles, true)).toBe(roles);
  });

  it("the dialog passes a role handler only where roles are offered", () => {
    const modal = SRC("UploadFileModal.jsx");
    expect(modal).toMatch(/const rolesShown = rolesOffered\(\);/);
    expect(modal).toMatch(/const actRoles = effectiveRoles\(roles\);/);
    expect(modal).toMatch(/roles=\{actRoles\}\s*onRole=\{\s*rolesShown\s*\?/);
    // Every server-facing use reads the effective roles.
    expect(modal.match(/roles: actRoles/g)?.length).toBe(3);
    const pane = SRC("ImportPreviewPane.jsx");
    expect(pane).toMatch(/\{onRole && \(\s*<Select/);
  });
});
