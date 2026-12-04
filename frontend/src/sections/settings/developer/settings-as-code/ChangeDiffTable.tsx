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
    {
      key: "add",
      label: `+${summary.add}`,
      color: summary.add > 0 ? "status.success.fg" : "text.disabled",
    },
    {
      key: "change",
      label: `~${summary.change + summary.adopt}`,
      color:
        summary.change + summary.adopt > 0 ? "text.secondary" : "text.disabled",
    },
    {
      key: "remove",
      label: `−${summary.remove}`,
      color: summary.remove > 0 ? "status.danger.fg" : "text.disabled",
    },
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
        <Table size="small">
          <TableHead>
            <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
              <TableCell sx={{ width: 92 }} />
              <TableCell sx={{ width: 220 }}>Setting</TableCell>
              <TableCell>Change</TableCell>
              <TableCell sx={{ width: 112 }}>Undo</TableCell>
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
                      whiteSpace: "nowrap",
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
                            <StatusBadge
                              role="danger"
                              variant="dot"
                              label={itemResult.message || "Failed"}
                            />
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
