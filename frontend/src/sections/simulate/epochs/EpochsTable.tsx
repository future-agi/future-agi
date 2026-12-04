import { Fragment, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  IconButton,
  Link,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import type { AgentFixRunApi } from "src/generated/api-contracts/api.schemas";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { fDateTime } from "src/utils/format-time";
import { modalityIcon } from "src/sections/agent-playground/connected/connectedAgentLabels";
import { EpochRowMenu } from "src/sections/simulate/environments/workspace/improvements/EpochMoreMenu";
import {
  EpochStatusCell,
  FixResult,
  HandOff,
} from "src/sections/simulate/environments/workspace/improvements/ImprovementsPanel";
import {
  fixName,
  formatCredits,
  originOf,
} from "src/sections/simulate/environments/workspace/improvements/fixRunView";

import { type EpochGroup, epochsLabel, versionLabel } from "./epochGroups";

const COLUMNS = [
  "Name",
  "Agent",
  "Status",
  "Version",
  "Pull request",
  "Result",
  "Cost",
  "Created",
  "",
];
const num = { fontVariantNumeric: "tabular-nums" };
const quiet = { typography: "s3", color: "text.subtitle" };
const dash = (
  <Typography sx={{ ...quiet, color: "text.disabled" }}>—</Typography>
);

const detailPath = (fix: AgentFixRunApi) =>
  paths.dashboard.simulate.environments.improvement(
    fix.environment_id,
    fix.id as string,
  );

// The group's header row, as the run detail's trace table draws one
// (TraceGroupHeaderRow): a chevron, the environment's name as a link, and how
// many epochs it has. Clicking the row folds the group.
function GroupHeaderRow({
  group,
  open,
  onToggle,
  colSpan,
}: {
  group: EpochGroup;
  open: boolean;
  onToggle: () => void;
  colSpan: number;
}) {
  return (
    <TableRow
      data-testid={`epoch-group-${group.envId}`}
      aria-expanded={open}
      onClick={onToggle}
      sx={{
        height: ROW_HEIGHT.default,
        cursor: "pointer",
        "&:hover td": { bgcolor: "action.hover" },
      }}
    >
      <TableCell
        colSpan={colSpan}
        sx={{
          py: 1.25,
          px: 2,
          bgcolor: "background.neutral",
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Stack direction="row" alignItems="center" spacing={0.75}>
          <IconButton
            size="small"
            aria-label={`${open ? "Collapse" : "Expand"} ${group.name}`}
            aria-expanded={open}
            onClick={(e: React.MouseEvent) => {
              e.stopPropagation();
              onToggle();
            }}
            sx={{ p: 0.25 }}
          >
            <Iconify
              icon={
                open
                  ? "solar:alt-arrow-down-linear"
                  : "solar:alt-arrow-right-linear"
              }
              width={12}
              sx={{ color: "text.tertiary", flexShrink: 0 }}
            />
          </IconButton>
          <Link
            component={RouterLink}
            href={paths.dashboard.simulate.environments.workspaceTab(
              group.envId,
              "improvements",
            )}
            onClick={(e: React.MouseEvent) => e.stopPropagation()}
            underline="hover"
            color="text.primary"
            sx={{ typography: "s2", fontWeight: 500 }}
          >
            {group.name}
          </Link>
          <Typography
            sx={{ ...quiet, ...num }}
          >{`· ${epochsLabel(group.count)}`}</Typography>
        </Stack>
      </TableCell>
    </TableRow>
  );
}

function EpochRow({
  fix,
  agentType,
  backTo,
  showAgent,
}: {
  fix: AgentFixRunApi;
  agentType: string | undefined;
  backTo: string;
  showAgent: boolean;
}) {
  const navigate = useNavigate();
  const icon = agentType ? modalityIcon({ modality: agentType }) : null;
  const version = versionLabel(fix);
  const backState = { back: backTo, backTo };
  return (
    <TableRow
      hover
      data-testid={`epoch-${fix.id}`}
      onClick={() => navigate(detailPath(fix), { state: backState })}
      sx={{ height: ROW_HEIGHT.default, cursor: "pointer" }}
    >
      <TableCell sx={{ maxWidth: 320 }}>
        <Link
          component={RouterLink}
          href={detailPath(fix)}
          state={backState}
          onClick={(e: React.MouseEvent) => e.stopPropagation()}
          underline="hover"
          color="text.primary"
          sx={{ typography: "s2", fontWeight: 600 }}
        >
          {fixName(fix)}
        </Link>
        <Typography noWrap sx={quiet}>
          {originOf(fix).label}
        </Typography>
      </TableCell>
      {showAgent && (
        <TableCell sx={{ maxWidth: 220 }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.75}
            minWidth={0}
          >
            {icon && (
              <Iconify
                icon={icon}
                width={14}
                sx={{ color: "text.subtitle", flexShrink: 0 }}
              />
            )}
            <Typography noWrap sx={{ typography: "s2" }}>
              {fix.agent?.name ?? "—"}
            </Typography>
          </Stack>
        </TableCell>
      )}
      <TableCell>{fix.state ? <EpochStatusCell fix={fix} /> : dash}</TableCell>
      <TableCell>
        {version ? (
          <Typography noWrap sx={{ typography: "s2", ...num }}>
            {version}
          </Typography>
        ) : (
          dash
        )}
      </TableCell>
      <TableCell>
        <HandOff fix={fix} />
      </TableCell>
      <TableCell sx={{ maxWidth: 240 }}>
        <FixResult fix={fix} />
      </TableCell>
      <TableCell>
        <Typography noWrap sx={{ typography: "s2", ...num }}>
          {formatCredits(fix.spent_credits)}
        </Typography>
      </TableCell>
      <TableCell>
        <Typography noWrap sx={quiet}>
          {fDateTime(fix.created_at)}
        </Typography>
      </TableCell>
      <TableCell align="right" sx={{ width: 48, pr: 1 }}>
        <EpochRowMenu fix={fix} />
      </TableCell>
    </TableRow>
  );
}

const SKELETON_ROWS = 6;

// The Epochs page's table: every epoch on the page, under its environment's
// header row when grouped (one group holding them all otherwise).
export default function EpochsTable({
  groups,
  grouped,
  agentTypes,
  backTo,
  isLoading,
  emptyMessage,
  showAgent = true,
}: {
  groups: EpochGroup[];
  grouped: boolean;
  agentTypes: Record<string, string>;
  backTo: string;
  isLoading: boolean;
  emptyMessage: string;
  showAgent?: boolean;
}) {
  const columns = showAgent ? COLUMNS : COLUMNS.filter((c) => c !== "Agent");
  // Groups start open; the person folds the ones they don't need.
  const [folded, setFolded] = useState<Record<string, boolean>>({});
  const toggle = (envId: string) =>
    setFolded((f) => ({ ...f, [envId]: !f[envId] }));
  const empty = !isLoading && groups.length === 0;
  return (
    <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
      <Table size="small" stickyHeader aria-label="Epochs">
        <TableHead>
          <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
            {columns.map((column) => (
              <TableCell key={column}>{column}</TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>
          {isLoading &&
            groups.length === 0 &&
            Array.from({ length: SKELETON_ROWS }, (_, row) => (
              // eslint-disable-next-line react/no-array-index-key
              <TableRow key={row} sx={{ height: ROW_HEIGHT.default }}>
                {columns.map((column) => (
                  <TableCell key={column}>
                    <Skeleton variant="rounded" height={10} width="60%" />
                  </TableCell>
                ))}
              </TableRow>
            ))}
          {empty && (
            <TableRow>
              <TableCell
                colSpan={columns.length}
                sx={{ py: 6, textAlign: "center" }}
              >
                <Typography sx={{ typography: "s2", color: "text.subtitle" }}>
                  {emptyMessage}
                </Typography>
              </TableCell>
            </TableRow>
          )}
          {groups.map((group) => (
            <Fragment key={group.envId}>
              {grouped && (
                <GroupHeaderRow
                  group={group}
                  open={!folded[group.envId]}
                  onToggle={() => toggle(group.envId)}
                  colSpan={columns.length}
                />
              )}
              {(!grouped || !folded[group.envId]) &&
                group.fixes.map((fix) => (
                  <EpochRow
                    key={fix.id}
                    fix={fix}
                    agentType={agentTypes[fix.environment_id]}
                    backTo={backTo}
                    showAgent={showAgent}
                  />
                ))}
            </Fragment>
          ))}
        </TableBody>
      </Table>
    </Box>
  );
}
