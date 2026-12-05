import { Fragment } from "react";
import {
  Box,
  Checkbox,
  FormControlLabel,
  MenuItem,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import { SubTasksCell } from "src/sections/simulate/environments/workspace/scenarios/ScenarioTableCells";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import { filterRows, type SplitFilters } from "../rlSplit";
import type { RlScenario, RlSet } from "../rlTypes";


interface SplitTableProps {
  rows: RlScenario[];
  sets: Record<string, RlSet>;
  moved: Record<string, RlSet>;
  // Locked: every row's set is fixed; the reason names the lock.
  fixedReason: string | null;
  canEdit: boolean;
  filters: SplitFilters;
  onFilters: (f: SplitFilters) => void;
  onMove: (key: string, set: RlSet) => void;
  onOpen: (row: unknown) => void;
}

const SET_LABEL: Record<RlSet, string> = { train: "Practice", test: "Exam" };


/*
  Step 3's table: one row per real scenario, grouped by use case, with its set
  and why. It reuses the Scenarios tab's cells (SubTasksCell) and row height,
  not ScenarioTable itself, whose columns and bulk actions are fixed inside it.
*/
export default function SplitTable({ rows, sets, moved, fixedReason, canEdit, filters, onFilters, onMove, onOpen }: SplitTableProps) {
  const useCases = [...new Set(rows.map((r) => r.useCase))].sort();
  const rules = new Map<string, string>();
  rows.forEach((r) => r.ruleIds.forEach((id, i) => rules.set(id, r.ruleLabels[i] || id)));
  const shown = filterRows(rows, sets, moved, filters);
  const groups = useCases
    .map((uc) => ({ uc, all: rows.filter((r) => r.useCase === uc), list: shown.filter((r) => r.useCase === uc) }))
    .filter((g) => g.list.length);

  return (
    <Stack spacing={1}>
      <Stack direction="row" spacing={1} sx={{ flexWrap: "wrap", rowGap: 1 }} alignItems="center">
        <TextField
          select
          size="small"
          label="Set"
          value={filters.set}
          onChange={(e) => onFilters({ ...filters, set: e.target.value as SplitFilters["set"] })}
          sx={{ minWidth: 140 }}
        >
          <MenuItem value="all">All</MenuItem>
          <MenuItem value="train">Practice</MenuItem>
          <MenuItem value="test">Exam</MenuItem>
        </TextField>
        <TextField
          select
          size="small"
          label="Use case"
          value={filters.useCase}
          onChange={(e) => onFilters({ ...filters, useCase: e.target.value })}
          sx={{ minWidth: 180 }}
        >
          <MenuItem value="">All use cases</MenuItem>
          {useCases.map((uc) => (
            <MenuItem key={uc} value={uc}>
              {uc}
            </MenuItem>
          ))}
        </TextField>
        <TextField
          select
          size="small"
          label="Pass rule"
          value={filters.rule}
          onChange={(e) => onFilters({ ...filters, rule: e.target.value })}
          sx={{ minWidth: 200, maxWidth: 320 }}
        >
          <MenuItem value="">All pass rules</MenuItem>
          {[...rules.entries()].map(([id, label]) => (
            <MenuItem key={id} value={id}>
              {label}
            </MenuItem>
          ))}
        </TextField>
        {!fixedReason && (
          <FormControlLabel
            control={<Checkbox size="small" checked={filters.movedOnly} onChange={(e) => onFilters({ ...filters, movedOnly: e.target.checked })} />}
            label={<Typography sx={{ typography: "s1" }}>Only moved by me</Typography>}
          />
        )}
        <Typography sx={{ typography: "s3", color: "text.tertiary", ml: "auto !important" }}>
          {shown.length} of {rows.length} scenarios
        </Typography>
      </Stack>
      <Box sx={{ overflowX: "auto" }}>
        <Table size="small" aria-label="Practice and exam tasks">
          <TableHead>
            <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
              <TableCell>Scenario</TableCell>
              <TableCell>Use case</TableCell>
              <TableCell>Pass rules</TableCell>
              <TableCell>Must pass</TableCell>
              <TableCell>Set</TableCell>
              <TableCell>Why</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {groups.map((g) => {
              const exam = g.all.filter((r) => sets[r.key] === "test").length;
              const practice = g.all.filter((r) => sets[r.key] === "train" || (!fixedReason && !sets[r.key])).length;
              return (
                <Fragment key={g.uc}>
                  <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                    <TableCell colSpan={6} sx={{ bgcolor: "action.hover" }}>
                      <Typography component="span" sx={{ typography: "s1", fontWeight: 500 }}>
                        {g.uc}
                      </Typography>
                      <Typography component="span" sx={{ typography: "s3", color: "text.tertiary", ml: 1 }}>
                        {practice} practice · {exam} exam
                      </Typography>
                    </TableCell>
                  </TableRow>
                  {g.list.map((r) => {
                    // Locked, a scenario in neither plan joined after the lock: it has no set.
                    const notInLock = Boolean(fixedReason) && !sets[r.key];
                    const set = sets[r.key] ?? "train";
                    return (
                      <TableRow
                        key={r.key}
                        hover
                        data-testid={`rl-split-row-${r.key}`}
                        onClick={() => onOpen(r.row)}
                        sx={{ height: ROW_HEIGHT.default, cursor: "pointer" }}
                      >
                        <TableCell sx={{ maxWidth: 280 }}>
                          <Typography noWrap sx={{ typography: "s1" }}>
                            {r.name}
                          </Typography>
                          <Typography noWrap sx={{ typography: "s3", color: "text.tertiary", fontFamily: "monospace" }}>
                            {r.key}
                          </Typography>
                        </TableCell>
                        <TableCell sx={{ maxWidth: 180 }}>
                          <Typography noWrap sx={{ typography: "s1", color: "text.secondary" }}>
                            {r.useCase}
                          </Typography>
                        </TableCell>
                        <TableCell sx={{ maxWidth: 280 }}>
                          <SubTasksCell subTasks={((r.row as { subTasks?: unknown[] })?.subTasks ?? r.ruleLabels) as never} limit={2} />
                        </TableCell>
                        <TableCell>
                          {r.mustPass && (
                            <Tooltip arrow title="Marks a scenario that blocks a release. It does not change how an attempt is graded.">
                              <Box component="span" role="img" aria-label="Must pass" sx={{ display: "inline-flex", color: "text.secondary" }}>
                                <Iconify icon="solar:shield-warning-linear" width={16} />
                              </Box>
                            </Tooltip>
                          )}
                        </TableCell>
                        <TableCell onClick={(e) => e.stopPropagation()}>
                          {fixedReason ? (
                            <Stack direction="row" spacing={0.5} alignItems="center" data-testid={`rl-split-fixed-${r.key}`}>
                              <Iconify icon="solar:lock-keyhole-linear" width={14} sx={{ color: "text.tertiary" }} />
                              <Typography sx={{ typography: "s1", color: notInLock ? "text.tertiary" : "text.primary" }}>
                                {notInLock ? "Not in this lock" : SET_LABEL[set]}
                              </Typography>
                            </Stack>
                          ) : (
                            <ViewerLock locked={!canEdit} title="You don't have permission to change the split.">
                              <ToggleButtonGroup
                                exclusive
                                size="small"
                                value={set}
                                disabled={!canEdit}
                                aria-label={`Set for ${r.name}`}
                                onChange={(_, v: RlSet | null) => v && v !== set && onMove(r.key, v)}
                              >
                                <ToggleButton value="train">
                                  Practice
                                </ToggleButton>
                                <ToggleButton value="test">
                                  Exam
                                </ToggleButton>
                              </ToggleButtonGroup>
                            </ViewerLock>
                          )}
                        </TableCell>
                        <TableCell sx={{ color: "text.secondary", whiteSpace: "nowrap" }}>
                          {notInLock ? "Added after the lock" : fixedReason ?? (moved[r.key] ? "You moved it" : "Proposed")}
                        </TableCell>
                      </TableRow>
                    );
                  })}
                </Fragment>
              );
            })}
          </TableBody>
        </Table>
      </Box>
    </Stack>
  );
}
