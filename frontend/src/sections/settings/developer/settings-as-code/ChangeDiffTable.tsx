import { Fragment, useState } from "react";
import {
  Box,
  IconButton,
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

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import type { ChangeResult, PlanChange, PlanSummaryCounts } from "./api";

type ExtendedPlanChange = PlanChange & {
  after_spec?: Record<string, unknown> | null;
  target_spec?: Record<string, unknown> | null;
};

function shortHash(hash?: string | null): string {
  if (!hash || hash === "absent") return "absent";
  return hash.length > 12 ? hash.slice(0, 12) : hash;
}

function SpecPreview({
  title,
  spec,
}: {
  title: string;
  spec: Record<string, unknown>;
}) {
  const model = typeof spec.model === "string" ? spec.model : null;
  const description =
    typeof spec.description === "string" ? spec.description : null;
  const messages = Array.isArray(spec.messages) ? spec.messages : null;
  const configuration =
    spec.configuration && typeof spec.configuration === "object"
      ? (spec.configuration as Record<string, unknown>)
      : null;
  const hasStructured = Boolean(
    model || description || messages?.length || configuration,
  );

  return (
    <Stack spacing={0.5} sx={{ minWidth: 0 }}>
      <Typography
        sx={{ typography: "s3", fontWeight: 600, color: "text.secondary" }}
      >
        {title}
      </Typography>
      {hasStructured ? (
        <Stack spacing={0.5}>
          {model && (
            <Typography sx={{ typography: "s3", color: "text.primary" }}>
              Model:{" "}
              <Box component="span" sx={{ fontFamily: "monospace" }}>
                {model}
              </Box>
            </Typography>
          )}
          {description && (
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              Description: {description}
            </Typography>
          )}
          {configuration && Object.keys(configuration).length > 0 && (
            <Typography
              sx={{
                typography: "s3",
                fontFamily: "monospace",
                color: "text.secondary",
                wordBreak: "break-word",
              }}
            >
              {`Config: ${JSON.stringify(configuration)}`}
            </Typography>
          )}
          {messages && messages.length > 0 && (
            <Stack spacing={0.5}>
              {messages.map((msg, idx) => {
                const rec =
                  msg && typeof msg === "object"
                    ? (msg as Record<string, unknown>)
                    : {};
                const role =
                  typeof rec.role === "string" ? rec.role : "message";
                const content =
                  typeof rec.content === "string"
                    ? rec.content
                    : typeof rec.content_file === "string"
                      ? `file: ${rec.content_file}`
                      : JSON.stringify(msg);
                return (
                  <Box
                    key={`${role}-${idx}`}
                    sx={{
                      px: 1,
                      py: 0.5,
                      borderRadius: 0.75,
                      bgcolor: "background.paper",
                      border: 1,
                      borderColor: "divider",
                    }}
                  >
                    <Typography
                      sx={{
                        typography: "s3",
                        fontWeight: 600,
                        color: "text.tertiary",
                      }}
                    >
                      {role ? role.charAt(0).toUpperCase() + role.slice(1) : ""}
                    </Typography>
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "text.primary",
                        whiteSpace: "pre-wrap",
                        wordBreak: "break-word",
                      }}
                    >
                      {content}
                    </Typography>
                  </Box>
                );
              })}
            </Stack>
          )}
        </Stack>
      ) : (
        <Box
          component="pre"
          sx={{
            m: 0,
            p: 1,
            borderRadius: 0.75,
            bgcolor: "background.paper",
            border: 1,
            borderColor: "divider",
            typography: "s3",
            fontFamily: "monospace",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
          }}
        >
          {JSON.stringify(spec, null, 2)}
        </Box>
      )}
    </Stack>
  );
}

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
  const [expandedKeys, setExpandedKeys] = useState<Record<string, boolean>>({});
  const toggleRow = (settingPath: string) =>
    setExpandedKeys((prev) => ({
      ...prev,
      [settingPath]: !prev[settingPath],
    }));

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
              <TableCell sx={{ width: 112 }} />
              <TableCell sx={{ width: 225 }}>Setting</TableCell>
              <TableCell>Change</TableCell>
              <TableCell sx={{ width: 100 }}>Undo</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {changes.map((rawChange) => {
              const c = rawChange as ExtendedPlanChange;
              const settingPath = `${c.kind}/${c.key}`;
              const itemResult = resultByPath.get(settingPath);
              const isIrreversible = !c.reversible;
              const isExpanded = Boolean(expandedKeys[settingPath]);
              const beforeSpec =
                c.before_spec && typeof c.before_spec === "object"
                  ? (c.before_spec as Record<string, unknown>)
                  : null;
              const afterSpec =
                (c.after_spec && typeof c.after_spec === "object"
                  ? c.after_spec
                  : c.target_spec && typeof c.target_spec === "object"
                    ? c.target_spec
                    : null) ?? null;

              return (
                <Fragment key={settingPath}>
                  <TableRow hover sx={{ height: ROW_HEIGHT.default }}>
                    <TableCell
                      sx={{
                        color: OP_COLOR[c.op],
                        fontWeight: 500,
                        whiteSpace: "nowrap",
                        verticalAlign: "top",
                      }}
                    >
                      <Stack direction="row" alignItems="center" spacing={0.5}>
                        <IconButton
                          size="small"
                          aria-label={
                            isExpanded
                              ? `Collapse details for ${settingPath}`
                              : `Expand details for ${settingPath}`
                          }
                          aria-expanded={isExpanded}
                          data-testid={`diff-row-toggle-${settingPath}`}
                          onClick={() => toggleRow(settingPath)}
                          sx={{ p: 0.25, color: "text.tertiary" }}
                        >
                          <Iconify
                            icon={
                              isExpanded
                                ? "solar:alt-arrow-down-linear"
                                : "solar:alt-arrow-right-linear"
                            }
                            width={14}
                          />
                        </IconButton>
                        <span>{OP_LABEL[c.op]}</span>
                      </Stack>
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
                  {isExpanded && (
                    <TableRow data-testid={`diff-row-details-${settingPath}`}>
                      <TableCell
                        colSpan={4}
                        sx={{
                          bgcolor: "background.neutral",
                          px: 2,
                          py: 1.5,
                        }}
                      >
                        <Stack spacing={1.25}>
                          <Stack
                            direction="row"
                            spacing={2}
                            flexWrap="wrap"
                            useFlexGap
                          >
                            <Typography
                              sx={{ typography: "s3", color: "text.secondary" }}
                            >
                              Revision:{" "}
                              <Box
                                component="span"
                                sx={{ fontFamily: "monospace" }}
                              >
                                {`${shortHash(c.base_hash)} → ${shortHash(c.target_hash)}`}
                              </Box>
                            </Typography>
                            {c.drift && (
                              <Typography
                                sx={{
                                  typography: "s3",
                                  color: "status.warning.fg",
                                  fontWeight: 500,
                                }}
                              >
                                Drifted in target workspace since last apply
                              </Typography>
                            )}
                            {c.undo_note && (
                              <Typography
                                sx={{
                                  typography: "s3",
                                  color: "text.secondary",
                                }}
                              >
                                {`Undo: ${c.undo_note}`}
                              </Typography>
                            )}
                          </Stack>
                          {beforeSpec && (
                            <SpecPreview
                              title="Current target specification"
                              spec={beforeSpec}
                            />
                          )}
                          {afterSpec && (
                            <SpecPreview
                              title="Incoming specification"
                              spec={afterSpec}
                            />
                          )}
                        </Stack>
                      </TableCell>
                    </TableRow>
                  )}
                </Fragment>
              );
            })}
          </TableBody>
        </Table>
      </TableContainer>
    </Stack>
  );
}
