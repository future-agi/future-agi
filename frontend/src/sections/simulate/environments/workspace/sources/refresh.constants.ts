import { plural } from "./sources.constants";

interface Citation {
  page?: number;
  row?: number;
}

const cite = ({ page, row }: Citation) =>
  page != null ? `Page ${page}` : `Row ${row}`;

const versionNames = (env?: string | null, scenarios?: string | null) =>
  [env && `environment ${env}`, scenarios && `scenarios ${scenarios}`]
    .filter(Boolean)
    .join(" and ");

// Reviewing what a source file changed since the environment's copy of it.
export const REFRESH_COPY = {
  // On the file's row in the Sources table.
  changedUpstream: "Changed",
  open: "Review changes",
  openFor: (filename: string) => `Review changes to ${filename}`,
  draftFirst: "Save or discard the current draft first.",
  title: (filename?: string) => `Changes to ${filename || "this file"}`,
  subtitle: (from: number, to: number, ago: string) =>
    `Your copy is version ${from}. Version ${to} arrived ${ago}.`,
  changed: (n: number) => `${plural(n, "change")} in the file`,
  stale: (n: number) => `${plural(n, "scenario")} out of date`,
  cite,
  affects: (names: string[]) =>
    names.length ? `Also updates ${names.join(", ")}` : "",
  staleReason: (ref: Citation) =>
    `${cite(ref)}, which it cites, is no longer in the file.`,
  include: (name: string) => `Update ${name}`,
  includeAll: (group: string) => `Update all: ${group}`,
  removed: "Removed",
  added: "Added",
  // On a change that is not ticked: what stays as it is.
  keptText: "Not updated. Keeps your current text.",
  keptScenario: "Not updated. The scenario stays as it is.",
  selected: (n: number, total: number) => `${n} of ${total} selected`,
  creates: (env: boolean, scenarios: boolean) =>
    `Saves a new ${[env && "environment", scenarios && "scenario"]
      .filter(Boolean)
      .join(" and ")} version`,
  cancel: "Cancel",
  apply: (n: number) => (n ? `Apply ${plural(n, "change")}` : "Apply changes"),
  applying: "Applying…",
  saved: (env?: string | null, scenarios?: string | null) =>
    `Saved as ${versionNames(env, scenarios)}`,
  viewHistory: "View history",
  empty: "No changes to review",
  emptyBody: "Your copy matches the current file.",
  loadError: "Couldn't load the changes",
  saveError: "Couldn't apply the changes. Try again.",
};
