import { fData } from "src/utils/format-number";

export const FOLDER_KIND = "folder";
export const ZIP_KIND = "zip";

export const kindOf = (item) =>
  item?.kind === ZIP_KIND ? ZIP_KIND : FOLDER_KIND;

export const uploadTitleFor = (kind) =>
  kind === ZIP_KIND ? "Upload a ZIP" : "Upload a folder";

export const uploadIconOf = (item) =>
  kindOf(item) === ZIP_KIND
    ? "solar:archive-linear"
    : "solar:folder-with-files-linear";

export const uploadDetailsOf = (item) =>
  [
    kindOf(item) === ZIP_KIND ? "ZIP" : null,
    item?.files == null
      ? null
      : `${item.files} file${item.files === 1 ? "" : "s"}`,
    fData(item?.bytes),
  ]
    .filter(Boolean)
    .join(" · ");
