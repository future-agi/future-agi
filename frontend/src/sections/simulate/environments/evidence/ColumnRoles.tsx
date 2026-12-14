import { MenuItem, TextField } from "@mui/material";

import { DATASET_COPY, ROLE_LABELS } from "./importCopy";
import type { ColumnRole } from "./sourcePanel";

// What each dataset column becomes in a scenario. A row is one caller's
// request; the other columns say who calls, how, what should happen, and
// which records the scenario starts from.

const ROLES = Object.keys(ROLE_LABELS) as ColumnRole[];
// One column holds the request, and one at most the expected outcome.
const ONCE: ReadonlySet<ColumnRole> = new Set(["request", "expected"]);

const NAME_RULES: [RegExp, ColumnRole][] = [
  [/(message|request|prompt|question)/, "request"],
  [/(type|tier|segment)/, "account"],
  [/(tone|mood|persona)/, "persona"],
  [/(resolution|expected|outcome|answer)/, "expected"],
  [/_id$/, "record"],
];

const guessRole = (name: string): ColumnRole =>
  NAME_RULES.find(([rule]) => rule.test(name.toLowerCase()))?.[1] ?? "ignore";

// Default roles from the column names; the first column to claim a role that
// is held once keeps it.
export function guessRoles(
  columns: { id: string; name: string }[],
): Record<string, ColumnRole> {
  const taken = new Set<ColumnRole>();
  return Object.fromEntries(
    columns.map(({ id, name }) => {
      let role = guessRole(name);
      if (ONCE.has(role) && taken.has(role)) role = "ignore";
      taken.add(role);
      return [id, role];
    }),
  );
}

export const hasRequest = (roles: Record<string, ColumnRole>) =>
  Object.values(roles).includes("request");

interface RoleSelectProps {
  column: { id: string; name: string };
  roles: Record<string, ColumnRole>;
  onChange: (roles: Record<string, ColumnRole>) => void;
}

// The role picker under a column's name. A role held once that another column
// has is disabled here.
export default function RoleSelect({
  column,
  roles,
  onChange,
}: RoleSelectProps) {
  const value = roles[column.id] ?? "ignore";
  const heldElsewhere = (role: ColumnRole) =>
    ONCE.has(role) &&
    Object.entries(roles).some(([id, one]) => id !== column.id && one === role);
  return (
    <TextField
      select
      size="small"
      fullWidth
      value={value}
      inputProps={{ "aria-label": DATASET_COPY.roleFor(column.name) }}
      onChange={(event) =>
        onChange({ ...roles, [column.id]: event.target.value as ColumnRole })
      }
    >
      {ROLES.map((role) => (
        <MenuItem key={role} value={role} disabled={heldElsewhere(role)}>
          {ROLE_LABELS[role]}
        </MenuItem>
      ))}
    </TextField>
  );
}
