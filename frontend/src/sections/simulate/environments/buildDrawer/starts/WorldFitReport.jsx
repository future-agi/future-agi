import PropTypes from "prop-types";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import {
  Box,
  ButtonBase,
  Collapse,
  Link,
  MenuItem,
  Select,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { T12, T13 } from "../drawerStyles";
import { fitVerdict } from "./worldFit";

const firstLower = (text) => `${text.charAt(0).toLowerCase()}${text.slice(1)}`;
// A case named only by its key reads as words ("a-deleted-policy" → "A deleted policy").
const readable = (title) =>
  /\s/.test(title)
    ? title
    : title
        .replace(/[-_]+/g, " ")
        .replace(/^./, (first) => first.toUpperCase());

const VERDICT = {
  ready: {
    label: "Ready",
    icon: "solar:check-circle-linear",
    tone: "status.success.fg",
  },
  partial: {
    label: "Partial",
    icon: "solar:danger-triangle-linear",
    tone: "status.warning.fg",
  },
  none: {
    label: "Can't be measured",
    icon: "solar:danger-triangle-linear",
    tone: "status.warning.fg",
  },
};

function TextLink({ children, onClick, disabled = false }) {
  return (
    <Link
      component="button"
      type="button"
      underline={disabled ? "none" : "hover"}
      disabled={disabled}
      onClick={onClick}
      sx={{
        ...T12,
        color: disabled ? "text.disabled" : "text.secondary",
        whiteSpace: "nowrap",
      }}
    >
      {children}
    </Link>
  );
}
TextLink.propTypes = {
  children: PropTypes.node,
  onClick: PropTypes.func,
  disabled: PropTypes.bool,
};

function PairRow({ row, agentName, agentTools, disabled, onPair, claimFocus }) {
  const ref = useRef(null);
  // A row that just moved to the other group takes the focus its old select had.
  useEffect(() => {
    if (claimFocus(row.world)) {
      ref.current?.querySelector('[role="combobox"]')?.focus();
    }
  }, [claimFocus, row.world]);
  return (
    <Stack
      ref={ref}
      direction="row"
      spacing={1.5}
      alignItems="center"
      sx={{ px: 1.5, py: 0.5, borderTop: "1px solid", borderColor: "divider" }}
    >
      <Typography
        noWrap
        sx={{ ...T13, fontFamily: "monospace", width: 190, flexShrink: 0 }}
      >
        {row.world}
      </Typography>
      <Box flex={1} minWidth={0}>
        <Select
          size="small"
          fullWidth
          value={row.agent || ""}
          displayEmpty
          disabled={disabled}
          inputProps={{ "aria-label": `${agentName}'s tool for ${row.world}` }}
          onChange={(event) => onPair(row.world, event.target.value || null)}
          sx={{
            ...T13,
            fontFamily: "monospace",
            "& .MuiSelect-select": { py: 0.5 },
          }}
        >
          <MenuItem value="" sx={{ ...T13, fontFamily: "monospace" }}>
            Not available
          </MenuItem>
          {agentTools.map((tool) => (
            <MenuItem
              key={tool.name}
              value={tool.name}
              sx={{ ...T13, fontFamily: "monospace" }}
            >
              {tool.name}
            </MenuItem>
          ))}
        </Select>
      </Box>
    </Stack>
  );
}
PairRow.propTypes = {
  row: PropTypes.object.isRequired,
  agentName: PropTypes.string.isRequired,
  agentTools: PropTypes.array.isRequired,
  disabled: PropTypes.bool,
  onPair: PropTypes.func.isRequired,
  claimFocus: PropTypes.func.isRequired,
};

const GROUP = {
  mapped: {
    label: "Mapped tools",
    icon: "solar:check-circle-linear",
    status: "success",
  },
  unmapped: {
    label: "Unmapped tools",
    icon: "solar:minus-circle-linear",
    status: "warning",
  },
};

const GROUPS = ["mapped", "unmapped"];

// The status icon of a group: its colour while it has tools of that status, grey at none.
function GroupIcon({ group, count }) {
  const status = count ? GROUP[group].status : "neutral";
  return (
    <Box
      component="span"
      aria-hidden
      data-status={status}
      sx={{
        display: "inline-flex",
        color: `status.${status}.fg`,
        flexShrink: 0,
      }}
    >
      <Iconify icon={GROUP[group].icon} width={16} />
    </Box>
  );
}
GroupIcon.propTypes = {
  group: PropTypes.oneOf(["mapped", "unmapped"]).isRequired,
  count: PropTypes.number.isRequired,
};

// One group of the pairing table.
function ToolGroup({
  group,
  rows,
  open,
  columns,
  onToggle,
  agentName,
  agentTools,
  disabled,
  onPair,
  claimFocus,
}) {
  const id = useId();
  const count = rows.length;
  const { label } = GROUP[group];
  // An empty group keeps its box, greyed out, with nothing to open.
  const empty = !count;
  return (
    <Box
      data-testid={`tool-group-${group}`}
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        overflow: "hidden",
      }}
    >
      <ButtonBase
        id={`${id}-heading`}
        disabled={empty}
        aria-expanded={empty ? undefined : open}
        aria-controls={empty ? undefined : `${id}-tools`}
        onClick={onToggle}
        sx={{
          width: 1,
          justifyContent: "flex-start",
          gap: 1,
          px: 1.5,
          py: 1.25,
          bgcolor: "background.neutral",
          "&:hover": { bgcolor: "action.hover" },
          "&.Mui-focusVisible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: -2,
          },
        }}
      >
        <GroupIcon group={group} count={count} />
        <Typography
          sx={{
            ...T13,
            fontWeight: 600,
            color: empty ? "text.secondary" : "text.primary",
          }}
        >
          {label}
        </Typography>
        <Box
          component="span"
          sx={{
            ...T12,
            px: 0.75,
            borderRadius: 0.75,
            bgcolor: "action.hover",
            color: "text.secondary",
          }}
        >
          {count}
        </Box>
        <Iconify
          icon={
            open && !empty
              ? "solar:alt-arrow-up-linear"
              : "solar:alt-arrow-down-linear"
          }
          width={14}
          sx={{
            ml: "auto",
            color: empty ? "text.disabled" : "text.secondary",
          }}
        />
      </ButtonBase>
      <Collapse in={open && !empty} unmountOnExit>
        <Box id={`${id}-tools`} role="region" aria-labelledby={`${id}-heading`}>
          {columns && (
            <Stack
              direction="row"
              spacing={1.5}
              sx={{
                px: 1.5,
                py: 0.75,
                borderTop: "1px solid",
                borderColor: "divider",
              }}
            >
              <Typography
                sx={{
                  ...T12,
                  color: "text.tertiary",
                  width: 190,
                  flexShrink: 0,
                }}
              >
                World tool
              </Typography>
              <Typography
                sx={{ ...T12, color: "text.tertiary", flex: 1 }}
              >{`${agentName}'s tool`}</Typography>
            </Stack>
          )}
          {rows.map((row) => (
            <PairRow
              key={row.world}
              row={row}
              agentName={agentName}
              agentTools={agentTools}
              disabled={disabled}
              onPair={onPair}
              claimFocus={claimFocus}
            />
          ))}
        </Box>
      </Collapse>
    </Box>
  );
}
ToolGroup.propTypes = {
  group: PropTypes.oneOf(["mapped", "unmapped"]).isRequired,
  rows: PropTypes.array.isRequired,
  open: PropTypes.bool.isRequired,
  // Whether this group shows the column headings: only the first open one does.
  columns: PropTypes.bool,
  onToggle: PropTypes.func.isRequired,
  agentName: PropTypes.string.isRequired,
  agentTools: PropTypes.array.isRequired,
  disabled: PropTypes.bool,
  onPair: PropTypes.func.isRequired,
  claimFocus: PropTypes.func.isRequired,
};

/*
  Which groups start open for a fit: Unmapped when it has tools, Mapped when every tool is
  mapped. Set again for another agent, version or world.
*/
const openFor = (key, rows) => {
  const anyUnmapped = rows.some((row) => !row.agent);
  return { key, mapped: !anyUnmapped, unmapped: anyUnmapped };
};

/**
 * How it fits (env-world-agent-picked, env-world-no-match): each world tool paired with the
 * agent's tool that does its job, or Not available. A case can be measured only when every
 * tool it needs is paired; the rest stay listed, never dropped. The suite is never rewritten.
 */
export default function WorldFitReport({
  agentName,
  fit,
  counting = false,
  disabled = false,
  lockedBenchmark = false,
  conversationOnly = false,
  onPair,
  onOtherWorld,
}) {
  const [showUnmeasured, setShowUnmeasured] = useState(false);
  const { verdict, requiresMappingReview } = fitVerdict(fit);
  const rows = fit.rows || [];
  const hasRows = rows.length > 0;
  const matched = rows.filter((row) => row.agent);
  const missing = rows.filter((row) => !row.agent);
  const platformActions = fit.platform_actions || [];
  const fitKey = [
    agentName,
    fit.agent?.version ?? "",
    ...rows.map((row) => row.world),
  ].join("\n");
  const [opened, setOpened] = useState(() => openFor(fitKey, rows));
  const open = opened.key === fitKey ? opened : openFor(fitKey, rows);
  if (open !== opened) setOpened(open);
  const toggle = (group) =>
    setOpened((was) => ({ ...was, [group]: !was[group] }));
  // The world tool whose row is moving groups, so its new select takes the focus.
  const moving = useRef(null);
  const claimFocus = useCallback((world) => {
    if (moving.current !== world) return false;
    moving.current = null;
    return true;
  }, []);
  // A pairing change moves the row to its group at once, and opens that group.
  const pair = (world, agentTool) => {
    const was = rows.find((row) => row.world === world);
    if (Boolean(was?.agent) !== Boolean(agentTool)) {
      const to = agentTool ? "mapped" : "unmapped";
      moving.current = world;
      setOpened((current) => ({ ...current, [to]: true }));
    }
    onPair(world, agentTool);
  };
  const rowsOf = { mapped: matched, unmapped: missing };
  const columnsIn = GROUPS.find((group) => open[group] && rowsOf[group].length);
  const groupProps = {
    agentName,
    agentTools: fit.agent_tools,
    disabled,
    onPair: pair,
    claimFocus,
  };
  const cases = (n) => `${n} ${n === 1 ? "case" : "cases"}`;
  const tasks = (n) => `${n} ${n === 1 ? "task" : "tasks"}`;

  if (lockedBenchmark || conversationOnly) {
    return (
      <Stack spacing={1.5}>
        <Stack direction="row" spacing={1} alignItems="flex-start">
          {counting ? (
            <Typography sx={{ ...T13, color: "text.secondary" }}>
              {conversationOnly
                ? "Checking cases for this endpoint…"
                : "Counting tasks for this benchmark…"}
            </Typography>
          ) : (
            <>
              <Iconify
                icon={VERDICT.ready.icon}
                width={14}
                sx={{ color: VERDICT.ready.tone, flexShrink: 0, mt: "2px" }}
              />
              <Typography sx={T13}>
                <Box component="span" sx={{ fontWeight: 600 }}>
                  {VERDICT.ready.label}
                </Box>
                {conversationOnly
                  ? `: all ${cases(fit.total)} can be measured over HTTP chat with ${agentName}.`
                  : `: all ${tasks(fit.total)} can be measured with ${agentName}.`}
              </Typography>
            </>
          )}
        </Stack>
        {hasRows && (
          <Box sx={{ pt: 0.5 }}>
            <Typography sx={{ ...T12, color: "text.secondary", mb: 1 }}>
              {conversationOnly
                ? "World tools in this environment (your HTTP chat agent runs conversationally without tool patching):"
                : "Benchmark tools provided by the locked world — matched automatically by name."}
            </Typography>
            <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
              {rows.map((row) => (
                <Box
                  key={row.world}
                  component="span"
                  sx={{
                    typography: "code_sm",
                    px: 0.75,
                    py: 0.25,
                    borderRadius: "4px",
                    bgcolor: "action.selected",
                    color: "text.secondary",
                  }}
                >
                  {row.world}
                </Box>
              ))}
            </Stack>
          </Box>
        )}
      </Stack>
    );
  }
  return (
    <Stack spacing={1.5}>
      <Stack direction="row" spacing={1} alignItems="flex-start">
        {counting ? (
          <Typography sx={{ ...T13, color: "text.secondary" }}>
            The cases this pairing measures haven&apos;t been counted yet.
          </Typography>
        ) : (
          <>
            <Iconify
              icon={VERDICT[verdict].icon}
              width={14}
              sx={{ color: VERDICT[verdict].tone, flexShrink: 0, mt: "2px" }}
            />
            <Typography sx={T13}>
              <Box component="span" sx={{ fontWeight: 600 }}>
                {requiresMappingReview
                  ? "Mapping needs review"
                  : VERDICT[verdict].label}
              </Box>
              {requiresMappingReview
                ? ": required tool inputs are missing. Review or change the mapping before running."
                : verdict === "ready"
                  ? `: all ${cases(fit.total)} can be measured with ${agentName}.`
                  : verdict === "partial"
                    ? `: ${fit.unmeasured.length} of ${cases(fit.total)} can't be measured. They stay listed, never dropped.`
                    : matched.length
                      ? `: no case has every tool it needs paired. Pair more below, or choose another world.`
                      : `: ${agentName} has none of this world's tools. Pair one below, or choose another world.`}
            </Typography>
          </>
        )}
      </Stack>
      {!counting && !requiresMappingReview && fit.split_coverage && (
        <Typography sx={T13}>
          {`${fit.split_coverage.train.runnable}/${fit.split_coverage.train.total} Train · ${fit.split_coverage.test.runnable}/${fit.split_coverage.test.total} Test scenarios runnable. Direct runs include both splits.`}
        </Typography>
      )}
      {hasRows && (
        <>
          <Typography sx={{ ...T12, color: "text.secondary", mt: -0.5 }}>
            A case can only be graded if your agent has the tool it needs. Pair
            each world tool with yours.
          </Typography>

          {!counting &&
            fit.rows
              .filter((row) => row.agent && row.missing_fields?.length)
              .map((row) => (
                <Typography
                  key={row.world}
                  sx={{ ...T12, color: "status.warning.fg" }}
                >
                  {`${row.agent} is missing fields needed by some cases for ${row.world}: ${row.missing_fields.join(", ")}. Adapt to review how these inputs are supplied, or change the pairing or agent. Failed cases cannot be excluded from a run.`}
                </Typography>
              ))}

          <Stack spacing={1.5}>
            {GROUPS.map((group) => (
              <ToolGroup
                key={group}
                group={group}
                rows={rowsOf[group]}
                open={open[group]}
                columns={group === columnsIn}
                onToggle={() => toggle(group)}
                {...groupProps}
              />
            ))}
          </Stack>
        </>
      )}

      {platformActions.length > 0 && (
        <Typography sx={{ ...T12, color: "text.secondary" }}>
          {`Runs for real on ${agentName}'s platform: ${platformActions
            .map((tool) =>
              tool.description
                ? `${tool.name} (${firstLower(tool.description).replace(/\.$/, "")})`
                : tool.name,
            )
            .join(" · ")}. The world can't redirect platform actions.`}
        </Typography>
      )}
      {hasRows && (
        <Typography sx={{ ...T12, color: "text.secondary" }}>
          Live: only the starting state is checked.
        </Typography>
      )}

      {!counting && fit.unmeasured.length > 0 && (
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            px: 1.5,
            py: 1,
          }}
        >
          <Stack direction="row" alignItems="baseline" spacing={1.5}>
            <Typography sx={{ ...T12, fontWeight: 600, flex: 1 }}>
              {`${cases(fit.unmeasured.length)} can't be measured with ${agentName}`}
            </Typography>
            <TextLink onClick={() => setShowUnmeasured((open) => !open)}>
              {showUnmeasured ? "Hide" : "Show which"}
            </TextLink>
            {onOtherWorld && (
              <TextLink onClick={onOtherWorld} disabled={disabled}>
                Choose another world
              </TextLink>
            )}
          </Stack>
          {showUnmeasured &&
            fit.unmeasured.map((one) => (
              <Typography
                key={one.key}
                noWrap
                sx={{ ...T12, color: "text.secondary", mt: 0.5 }}
              >
                {readable(one.title)}
              </Typography>
            ))}
        </Box>
      )}

      {hasRows && (
        <Stack
          direction="row"
          spacing={1}
          alignItems="flex-start"
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            bgcolor: "action.hover",
            px: 1.5,
            py: 1,
          }}
        >
          <Iconify
            icon="solar:info-circle-linear"
            width={14}
            sx={{ color: "text.secondary", flexShrink: 0, mt: "1px" }}
          />
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {`${agentName} is tested live and calls its own tools; this world only grades it. Test a simulated copy for simulated tools.`}
          </Typography>
        </Stack>
      )}
    </Stack>
  );
}
WorldFitReport.propTypes = {
  agentName: PropTypes.string.isRequired,
  fit: PropTypes.object.isRequired,
  // The fit's counts are of another pairing than its rows show.
  counting: PropTypes.bool,
  disabled: PropTypes.bool,
  lockedBenchmark: PropTypes.bool,
  conversationOnly: PropTypes.bool,
  // (worldTool, agentTool or null): the person pairs a world tool with one of the agent's.
  onPair: PropTypes.func.isRequired,
  onOtherWorld: PropTypes.func,
};
