import type { ComponentType } from "react";
import {
  CustomColCellRenderer,
  CustomColLoadingSkeleton,
} from "./CustomColumnCells";

type CallRow = Record<string, unknown>;

export interface CallLogsColumnDef {
  field?: string;
  colId?: string;
  headerName?: string;
  hide?: boolean;
  flex?: number;
  minWidth?: number;
  cellRenderer?: ComponentType<{ value?: unknown }>;
  valueGetter?: (params: { data?: CallRow }) => string | null;
}

// A column as the page's Columns menu holds it.
export interface CallLogsColumnChoice {
  id?: string;
  field?: string;
  name?: string;
  isVisible?: boolean;
  groupBy?: string;
}

// /eval-attributes serves Vapi attribute paths with namespace prefixes
// (call.*, vapi.*) but /list_voice_calls returns them as flat keys.
// Whitelisted: a generic "drop leading segments" would false-positive on
// paths like phone_number.id → row.id.
const VOICE_FLAT_NAMESPACE_PREFIXES = ["call.", "vapi."];

const nestedValue = (row: CallRow, path: string) =>
  path
    .split(".")
    .reduce<unknown>(
      (value, key) =>
        value === null || value === undefined
          ? undefined
          : (value as Record<string, unknown>)[key],
      row,
    );

export function customColumnValue(row: CallRow | undefined, id: string) {
  if (!row) return null;
  let value = row[id];
  if (value === undefined && id.includes(".")) value = nestedValue(row, id);
  if (value === undefined) {
    const prefix = VOICE_FLAT_NAMESPACE_PREFIXES.find((p) => id.startsWith(p));
    if (prefix) value = row[id.slice(prefix.length)];
  }
  if (value === undefined || value === null) return null;
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

const customColumnDef = (
  { id = "", name, isVisible }: CallLogsColumnChoice,
  isLoading: boolean,
): CallLogsColumnDef => ({
  headerName: name,
  // colId (not field) so AG Grid doesn't deep-resolve the dotted path:
  // list_voice_calls returns flat rows and the valueGetter resolves them.
  colId: id,
  flex: 0,
  minWidth: 120,
  hide: isVisible === false,
  cellRenderer: isLoading ? CustomColLoadingSkeleton : CustomColCellRenderer,
  valueGetter: ({ data }) => customColumnValue(data, id),
});

// The grid's columns with the page's visibility and order applied, and the
// page's custom columns added.
export function layOutColumns(
  columnDefs: CallLogsColumnDef[],
  choices: CallLogsColumnChoice[],
  isLoading: boolean,
) {
  const visible = new Map<string, boolean>();
  const orderIndex = new Map<string | undefined, number>();
  choices.forEach((choice, index) => {
    if (choice.field) {
      visible.set(choice.field, choice.isVisible !== false);
      orderIndex.set(choice.field, index);
    }
    // colId key so customs sort into their own store position.
    if (choice.groupBy === "Custom Columns") orderIndex.set(choice.id, index);
  });

  const updated = columnDefs.map((col) =>
    col.field && visible.has(col.field)
      ? { ...col, hide: !visible.get(col.field) }
      : { ...col },
  );
  const existingFields = new Set(columnDefs.map((col) => col.field));
  const custom = choices
    .filter(
      (choice) =>
        choice.groupBy === "Custom Columns" && !existingFields.has(choice.id),
    )
    .map((choice) => customColumnDef(choice, isLoading));

  // Sort base + custom together so customs sit flat at their own positions.
  const position = (col: CallLogsColumnDef) =>
    orderIndex.get(col?.field ?? col?.colId) ?? Infinity;
  return [...updated, ...custom].sort((a, b) => position(a) - position(b));
}

// What the page's Columns menu lists: the base columns and the eval ones.
export const columnChoices = (columnDefs: CallLogsColumnDef[]) =>
  columnDefs.flatMap(({ field, headerName, hide }) =>
    field
      ? [
          {
            id: field,
            field,
            name: headerName || field,
            isVisible: !hide,
            groupBy: /^[0-9a-f-]{36}/.test(field)
              ? "Evaluation Metrics"
              : "Call Columns",
          },
        ]
      : [],
  );

const choiceId = (choice?: CallLogsColumnChoice) => choice?.field || choice?.id;

// The page's columns in the order the grid now shows, or null when nothing
// moved. Columns the grid doesn't show keep their order at the end.
export function reorderChoices(
  choices: CallLogsColumnChoice[],
  gridOrder: string[],
) {
  const byId = new Map(choices.map((choice) => [choiceId(choice), choice]));
  const moved = gridOrder.flatMap((id) => byId.get(id) ?? []);
  const shown = new Set<string | undefined>(gridOrder);
  const next = [
    ...moved,
    ...choices.filter((choice) => !shown.has(choiceId(choice))),
  ];
  const sameOrder =
    next.length === choices.length &&
    next.every(
      (choice, index) => choiceId(choice) === choiceId(choices[index]),
    );
  return sameOrder ? null : next;
}
