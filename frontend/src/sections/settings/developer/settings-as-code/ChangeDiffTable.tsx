import {
  Box,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";

import StatusBadge from "src/components/status-badge";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import type { ChangeResult, PlanChange, PlanSummaryCounts } from "./api";

const OP_LABEL: Record<PlanChange["op"], string> = {
  add: "+ Add",
  change: "~ Change",
  adopt: "~ Adopt",
  remove: "− Remove",
  revert: "~ Revert",
  restore: "+ Restore",
  release: "− Release",
};

const OP_COLOR: Record<PlanChange["op"], string> = {
  add: "status.success.fg",
  restore: "status.success.fg",
  change: "text.secondary",
  adopt: "text.secondary",
  revert: "text.secondary",
  remove: "status.danger.fg",
  release: "status.danger.fg",
};

interface ChangeDiffTableProps {
  changes: PlanChange[];
  summary: PlanSummaryCounts;
  results?: ChangeResult[];
}

export default function ChangeDiffTable({
  changes,
  summary,
  results = [],
}: ChangeDiffTableProps) {
  const resultByPath = new Map<string, ChangeResult>();
  for (const res of results) {
    resultByPath.set(`${res.kind}/${res.key}`, res);
  }

  const counts = [
    ...(summary.add > 0
      ? [
          {
            key: "add",
            label: `+${summary.add}`,
            color: "status.success.fg",
          },
        ]
      : []),
    ...(summary.change + summary.adopt > 0
      ? [
          {
            key: "change",
            label: `~${summary.change + summary.adopt}`,
            color: "text.secondary",
          },
        ]
      : []),
    ...(summary.remove > 0
      ? [
          {
            key: "remove",
            label: `−${summary.remove}`,
            color: "status.danger.fg",
          },
        ]
      : []),
  ];

  if (changes.length === 0) {
    return (
      <Box sx={{ py: 2 }}>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          No changes — this workspace already matches.
        </Typography>
      </Box>
    );
  }

  return (
    <Stack spacing={1.5}>
      <Stack direction="row" spacing={2} alignItems="center">
        {counts.map((c) => (
          <Typography
            key={c.key}
            sx={{ typography: "s1", fontWeight: 600, color: c.color }}
          >
            {c.label}
          </Typography>
        ))}
        {summary.adopt > 0 && (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {summary.adopt === 1
              ? "Includes 1 adopted setting"
              : `Includes ${summary.adopt} adopted settings`}
          </Typography>
        )}
      </Stack>

      <TableContainer>
        <Table size="small" sx={{ tableLayout: "fixed", width: "100%" }}>
          <TableHead>
            <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
              <TableCell sx={{ width: 88 }} />
              <TableCell sx={{ width: 225 }}>Setting</TableCell>
              <TableCell>Change</TableCell>
              <TableCell sx={{ width: 100 }}>Undo</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {changes.map((c) => {
              const settingPath = `${c.kind}/${c.key}`;
              const itemResult = resultByPath.get(settingPath);
              const isIrreversible = !c.reversible;

              return (
                <TableRow
                  key={settingPath}
                  hover
                  sx={{ height: ROW_HEIGHT.default }}
                >
                  <TableCell
                    sx={{
                      color: OP_COLOR[c.op],
                      fontWeight: 500,
                      whiteSpace: "nowrap",
                      verticalAlign: "top",
                    }}
                  >
                    {OP_LABEL[c.op]}
                  </TableCell>
                  <TableCell
                    sx={{
                      fontFamily: "monospace",
                      overflowWrap: "anywhere",
                      verticalAlign: "top",
                    }}
                  >
                    {settingPath}
                  </TableCell>
                  <TableCell
                    sx={{ color: "text.secondary", verticalAlign: "top" }}
                  >
                    <Stack spacing={0.5}>
                      <Typography
                        component="span"
                        sx={{ typography: "s1", color: "text.secondary" }}
                      >
                        {c.summary}
                      </Typography>
                      {itemResult && (
                        <Box>
                          {itemResult.status === "applied" && (
                            <StatusBadge
                              role="success"
                              variant="dot"
                              label="Applied"
                            />
                          )}
                          {itemResult.status === "failed" && (
                            <Stack spacing={0.25}>
                              <Box>
                                <StatusBadge
                                  role="danger"
                                  variant="dot"
                                  label="Failed"
                                />
                              </Box>
                              {itemResult.message && (
                                <Typography
                                  sx={{
                                    typography: "s3",
                                    color: "status.danger.fg",
                                  }}
                                >
                                  {itemResult.message}
                                </Typography>
                              )}
                            </Stack>
                          )}
                          {itemResult.status === "not_started" && (
                            <StatusBadge
                              role="neutral"
                              variant="dot"
                              label="Not started"
                            />
                          )}
                        </Box>
                      )}
                    </Stack>
                  </TableCell>
                  <TableCell
                    sx={{
                      color: isIrreversible
                        ? "status.danger.fg"
                        : "text.secondary",
                      whiteSpace: "nowrap",
                      verticalAlign: "top",
                    }}
                  >
                    <Tooltip title={c.undo_note || ""} placement="top">
                      <span tabIndex={0}>
                        {isIrreversible ? "Irreversible" : "Reversible"}
                      </span>
                    </Tooltip>
                  </TableCell>
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      </TableContainer>
    </Stack>
  );
}
