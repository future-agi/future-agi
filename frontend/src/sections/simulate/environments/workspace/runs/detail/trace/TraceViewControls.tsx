import type { ReactNode } from "react";
import { Chip, FormControlLabel, Stack, Switch } from "@mui/material";

import { TraceGroupByPicker } from "./TracePickers";
import type { GROUPINGS } from "./traceTable.constants";

// The toolbar's left side: how the calls are grouped and what narrows them.
export default function TraceViewControls({
  groupBy,
  groupings,
  onGroupByChange,
  allOpen,
  onToggleAll,
  filterButton,
  affectedCalls,
  onDismissAffected,
}: {
  groupBy: string;
  groupings: typeof GROUPINGS;
  onGroupByChange: (groupBy: string) => void;
  allOpen: boolean;
  onToggleAll: () => void;
  filterButton: ReactNode;
  // Calls handed over from a diagnosis issue; shown as their own chip rather
  // than a Filter-panel field, since the panel cannot express an id list.
  affectedCalls: number;
  onDismissAffected: () => void;
}) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      spacing={1.25}
      useFlexGap
    >
      <TraceGroupByPicker
        value={groupBy}
        options={groupings}
        onChange={onGroupByChange}
      />
      {groupBy && (
        <FormControlLabel
          control={
            <Switch size="small" checked={allOpen} onChange={onToggleAll} />
          }
          label="Expand all"
          sx={{
            ml: 0.5,
            mr: 0,
            flexShrink: 0,
            ".MuiFormControlLabel-label": {
              typography: "s2",
              whiteSpace: "nowrap",
            },
          }}
        />
      )}
      {filterButton}
      {affectedCalls > 0 && (
        <Chip
          size="small"
          label={`${affectedCalls} affected call${affectedCalls === 1 ? "" : "s"}`}
          onDelete={onDismissAffected}
        />
      )}
    </Stack>
  );
}
