// The real upload route accepts only declared fields. Keep the role picker,
// validation and multipart body on the same capability check so that no
// selection is silently dropped. Prototype mocks accept the full form.
import {
  isSurfaceShown,
  launchState,
  showUnreleasedParts,
} from "src/launch/launchSwitch";
import { isPrototypeMode } from "src/utils/prototype";
import { acceptedFields } from "src/api/contracts/strictBody";
import { ROLE_OPTIONS } from "./importFile";

export const UPLOAD_BODY = "CreateDatasetFromLocalFileRequest";

// Roles under which a column is imported as a plain column, as dev does.
export const COLUMN_AS_IS_ROLES = Object.freeze([
  "input",
  "expected",
  "metadata",
]);

export const ROLES_NOT_KEPT_LINE =
  "Column roles aren't saved here: every column is imported as a plain column.";

const roleLabel = (value) =>
  ROLE_OPTIONS.find((r) => r.value === value)?.label ?? String(value);

// The wire fields are served by the upload route; the show-unreleased switch
// offers them, and with it off a launch build needs the surface's claim.
function claimedAtLaunch(surface) {
  const { launch, madeReal } = launchState();
  return !launch || showUnreleasedParts() || madeReal.has(surface);
}

/** True when the upload can offer and send this field. */
export function uploadAccepts(field, mockMode = isPrototypeMode()) {
  if (mockMode) return true;
  if (!acceptedFields(UPLOAD_BODY).includes(field)) return false;
  if (field === "column_roles")
    return (
      isSurfaceShown("dataset.imports.columnRoles") &&
      claimedAtLaunch("dataset.imports.columnRoles")
    );
  if (field === "import_options")
    return (
      isSurfaceShown("dataset.imports.transforms") &&
      claimedAtLaunch("dataset.imports.transforms")
    );
  return true;
}

/**
 * The multipart body of an upload.
 * @param {{name: string, modelType: string, file: File, source?: string, roles?: object,
 *   flatten?: boolean, parseJson?: boolean}} form
 */
export function uploadFormData(
  {
    name,
    modelType,
    file,
    source,
    roles = {},
    flatten = false,
    parseJson = false,
  },
  mockMode = isPrototypeMode(),
) {
  const fd = new FormData();
  fd.append("new_dataset_name", name);
  fd.append("model_type", modelType);
  fd.append("file", file);
  if (source != null) fd.append("source", source);
  if (uploadAccepts("column_roles", mockMode))
    fd.append("column_roles", JSON.stringify(roles ?? {}));
  if (uploadAccepts("import_options", mockMode))
    fd.append(
      "import_options",
      JSON.stringify({
        flatten: Boolean(flatten),
        parse_json: Boolean(parseJson),
      }),
    );
  return fd;
}

/**
 * Why Import is blocked because dev cannot honour a choice, or null.
 * @param {{roles?: object, columns?: string[], flatten?: boolean,
 *   parseJson?: boolean}} s
 */
export function uploadServerBlock(
  { roles = {}, columns = [], flatten = false, parseJson = false },
  mockMode = isPrototypeMode(),
) {
  if (flatten && !uploadAccepts("import_options", mockMode))
    return "Flatten nested JSON isn't supported: the file is imported as it is. Turn Flatten off to import.";
  if (parseJson && !uploadAccepts("import_options", mockMode))
    return "Read JSON in text cells isn't supported: the file is imported as it is. Turn it off to import.";
  if (uploadAccepts("column_roles", mockMode)) {
    const names = columns?.length ? columns : Object.keys(roles ?? {});
    for (const role of ["id", "tags", "split"]) {
      if (names.filter((name) => roles?.[name] === role).length > 1)
        return `Choose only one ${roleLabel(role)} column.`;
    }
  } else {
    const names = columns?.length ? columns : Object.keys(roles ?? {});
    const bad = names.find(
      (c) => roles?.[c] && !COLUMN_AS_IS_ROLES.includes(roles[c]),
    );
    if (bad)
      return `The ${roleLabel(roles[bad])} role isn't supported: every column of the file is imported. Set “${bad}” to Input, Expected or Metadata to import.`;
  }
  return null;
}

/** Don't offer a role picker when the upload imports plain columns. */
export const rolesOffered = (mockMode = isPrototypeMode()) =>
  uploadAccepts("column_roles", mockMode);

const NO_ROLES = Object.freeze({});

/** The roles the dialog acts on: none where roles are not offered. */
export const effectiveRoles = (roles, mockMode = isPrototypeMode()) =>
  rolesOffered(mockMode) ? roles ?? NO_ROLES : NO_ROLES;

/** The one line the dialog shows when roles are not kept (null otherwise). */
export const rolesNoteOf = (mockMode = isPrototypeMode()) =>
  uploadAccepts("column_roles", mockMode) ? null : ROLES_NOT_KEPT_LINE;
