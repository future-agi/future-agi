import PropTypes from "prop-types";
import { useState } from "react";
import {
  keyframes,
  Box,
  ButtonBase,
  Collapse,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { withStockDensity } from "src/theme/stock-density";
import {
  modalityLabel,
  sourceLabel,
} from "src/sections/agent-playground/connected/connectedAgentLabels";
import usePrefersReducedMotion from "../../components/usePrefersReducedMotion";
import { T12, T13, focusRing } from "../../buildDrawer/drawerStyles";
import { readableCase } from "../../buildDrawer/starts/worldFit";

const mono = { fontFamily: "monospace" };
const cardSx = { border: "1px solid", borderColor: "divider", borderRadius: 1 };
const skeletonSx = { "& .MuiSkeleton-root": { bgcolor: "divider" } };
const rowSx = (first) => ({
  px: 1.5,
  py: 1,
  borderTop: first ? "none" : "1px solid",
  borderColor: "divider",
});

const tick = keyframes`
  from { transform: rotate(0deg); }
  to { transform: rotate(360deg); }
`;

// The agent being connected: what it is, where it comes from, what it says it does.
export function AgentCard({ agent, version }) {
  return (
    <Stack
      direction="row"
      spacing={1.25}
      alignItems="flex-start"
      sx={{ ...cardSx, px: 1.5, py: 1.25 }}
    >
      <Iconify
        icon={
          agent.modality === "voice"
            ? "solar:phone-linear"
            : "solar:chat-round-line-linear"
        }
        width={14}
        sx={{ color: "text.secondary", flexShrink: 0, mt: "2px" }}
      />
      <Box minWidth={0} flex={1}>
        <Stack direction="row" spacing={0.75} alignItems="baseline">
          <Typography noWrap sx={{ ...T13, fontWeight: 600 }}>
            {agent.name}
          </Typography>
          {version && (
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              {version}
            </Typography>
          )}
        </Stack>
        <Typography sx={{ ...T12, color: "text.secondary", mt: 0.25 }}>
          {[sourceLabel(agent.source), modalityLabel(agent)].join(" · ")}
        </Typography>
        {agent.description && (
          <Typography
            sx={{
              ...T12,
              mt: 0.75,
              display: "-webkit-box",
              WebkitLineClamp: 3,
              WebkitBoxOrient: "vertical",
              overflow: "hidden",
            }}
          >
            {agent.description}
          </Typography>
        )}
      </Box>
    </Stack>
  );
}
AgentCard.propTypes = {
  agent: PropTypes.object.isRequired,
  version: PropTypes.string,
};

export function StatusCard({ status }) {
  const reduce = usePrefersReducedMotion();
  return (
    <Stack
      direction="row"
      spacing={1.25}
      alignItems="flex-start"
      sx={{ ...cardSx, px: 1.5, py: 1.25 }}
    >
      <Iconify
        icon={status.busy ? "solar:clock-circle-linear" : status.icon}
        width={14}
        sx={{
          color: status.busy ? "text.secondary" : status.tone,
          flexShrink: 0,
          mt: "2px",
          // The clock turns while the backend works.
          ...(status.busy && !reduce
            ? { animation: `${tick} 2.4s linear infinite` }
            : {}),
        }}
      />
      <Box minWidth={0}>
        <Typography sx={{ ...T13, fontWeight: 600 }}>{status.title}</Typography>
        <Typography sx={{ ...T12, color: "text.secondary", mt: 0.25 }}>
          {status.text}
        </Typography>
      </Box>
    </Stack>
  );
}
StatusCard.propTypes = { status: PropTypes.object.isRequired };

// A titled card; with `count` its body opens and closes from the title row.
function Section({ title, count, hint, defaultOpen = true, children }) {
  const reduce = usePrefersReducedMotion();
  const [open, setOpen] = useState(defaultOpen);
  const collapsible = count != null;
  const heading = (
    <Stack direction="row" spacing={0.75} alignItems="center">
      <Typography sx={{ ...T13, fontWeight: 600 }}>{title}</Typography>
      {collapsible && (
        <Typography sx={{ ...T12, color: "text.secondary" }}>
          {count}
        </Typography>
      )}
      {collapsible && (
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={13}
          sx={{
            color: "text.secondary",
            transform: open ? "rotate(180deg)" : "none",
            transition: reduce ? "none" : "transform 150ms ease",
          }}
        />
      )}
    </Stack>
  );
  return (
    <Box>
      {collapsible ? (
        <ButtonBase
          aria-expanded={open}
          onClick={() => setOpen((was) => !was)}
          sx={{
            borderRadius: 0.5,
            "&.Mui-focusVisible": (t) => focusRing(t),
          }}
        >
          {heading}
        </ButtonBase>
      ) : (
        heading
      )}
      {hint && (
        <Typography sx={{ ...T12, color: "text.secondary", mt: 0.25 }}>
          {hint}
        </Typography>
      )}
      <Collapse in={open} timeout={reduce ? 0 : "auto"}>
        <Box sx={{ ...cardSx, mt: 1 }}>{children}</Box>
      </Collapse>
    </Box>
  );
}
Section.propTypes = {
  title: PropTypes.string.isRequired,
  count: PropTypes.number,
  hint: PropTypes.string,
  defaultOpen: PropTypes.bool,
  children: PropTypes.node,
};

// What a row says about the agent: found under the same name, under another name, or not at all.
const toolMatch = (row) =>
  !row.agent
    ? {
        icon: "solar:minus-circle-linear",
        color: "text.secondary",
        label: "Not found",
      }
    : {
        icon: "solar:check-circle-linear",
        color: "status.success.fg",
        label: row.agent === row.world ? "Found" : "Found as",
        alias: row.agent === row.world ? null : row.agent,
      };

export function ToolList({ rows, tools, extras, agent }) {
  const about = Object.fromEntries(
    tools.map((tool) => [tool.name, tool.description]),
  );
  return (
    <Box>
      <Section
        title="Tools"
        hint={`The tools this environment calls, looked up in ${agent}.`}
      >
        {rows.map((row, index) => {
          const match = toolMatch(row);
          return (
            <Box key={row.world} sx={rowSx(index === 0)}>
              <Stack
                direction="row"
                spacing={1.5}
                alignItems="center"
                justifyContent="space-between"
              >
                <Typography noWrap sx={{ ...T13, ...mono, minWidth: 0 }}>
                  {row.world}
                </Typography>
                <Stack
                  direction="row"
                  spacing={0.5}
                  alignItems="center"
                  sx={{ flexShrink: 0, color: match.color }}
                >
                  <Iconify icon={match.icon} width={13} />
                  <Typography sx={{ ...T12, color: "inherit" }}>
                    {match.label}
                  </Typography>
                  {match.alias && (
                    <Typography sx={{ ...T12, ...mono, color: "text.primary" }}>
                      {match.alias}
                    </Typography>
                  )}
                </Stack>
              </Stack>
              {about[row.world] && (
                <Typography sx={{ ...T12, color: "text.secondary", mt: 0.25 }}>
                  {about[row.world]}
                </Typography>
              )}
            </Box>
          );
        })}
      </Section>
      {extras.length > 0 && (
        <Typography sx={{ ...T12, color: "text.secondary", mt: 0.75 }}>
          {`Also in ${agent}: `}
          <Box component="span" sx={{ ...mono, color: "text.primary" }}>
            {extras.map((one) => one.name).join(", ")}
          </Box>
        </Typography>
      )}
    </Box>
  );
}
ToolList.propTypes = {
  rows: PropTypes.array.isRequired,
  tools: PropTypes.array.isRequired,
  extras: PropTypes.array.isRequired,
  agent: PropTypes.string.isRequired,
};

// The world's rules; the ones the agent's instructions may break carry what it says.
export function RuleList({ rules, conflicts, agent }) {
  const clash = Object.fromEntries(conflicts.map((one) => [one.rule, one]));
  return (
    <Section
      title="Rules"
      count={rules.length}
      defaultOpen={conflicts.length > 0}
      hint={
        conflicts.length
          ? `${conflicts.length} may clash with ${agent}'s instructions. Runs still grade against the rule.`
          : `None clash with ${agent}'s instructions.`
      }
    >
      {rules.map((rule, index) => (
        <Box key={rule.id} sx={rowSx(index === 0)}>
          <Typography sx={T13}>{rule.text}</Typography>
          {clash[rule.id] && (
            <Stack direction="row" spacing={0.75} sx={{ mt: 0.25 }}>
              <Iconify
                icon="solar:danger-triangle-linear"
                width={13}
                sx={{ color: "status.warning.fg", flexShrink: 0, mt: "2px" }}
              />
              <Typography sx={{ ...T12, color: "text.secondary" }}>
                {`${agent}'s instructions say: “${clash[rule.id].agent}”`}
              </Typography>
            </Stack>
          )}
        </Box>
      ))}
    </Section>
  );
}
RuleList.propTypes = {
  rules: PropTypes.array.isRequired,
  conflicts: PropTypes.array.isRequired,
  agent: PropTypes.string.isRequired,
};

// The suite's cases; ones that need a tool the agent lacks show as not measured.
export function CaseList({ scenarios, unmeasured }) {
  return (
    <Section
      title="Cases"
      count={scenarios.length}
      defaultOpen={unmeasured.length > 0}
      hint={
        unmeasured.length
          ? `${unmeasured.length} need a tool the agent doesn't have. They show as not measured in runs.`
          : "Every case can be measured."
      }
    >
      {scenarios.map((one, index) => {
        const skipped = unmeasured.includes(one.key);
        return (
          <Stack
            key={one.key}
            direction="row"
            spacing={1.5}
            alignItems="center"
            justifyContent="space-between"
            sx={rowSx(index === 0)}
          >
            <Typography
              sx={{
                ...T13,
                minWidth: 0,
                color: skipped ? "text.secondary" : "text.primary",
              }}
            >
              {readableCase(one.title)}
            </Typography>
            {skipped && (
              <Typography
                sx={{ ...T12, color: "text.secondary", flexShrink: 0 }}
              >
                Not measured
              </Typography>
            )}
          </Stack>
        );
      })}
    </Section>
  );
}
CaseList.propTypes = {
  scenarios: PropTypes.array.isRequired,
  unmeasured: PropTypes.array.isRequired,
};

// Before the review has answered: shaped like the tools, rules and cases it fills.
function ReviewSkeletonBase() {
  return (
    <Stack spacing={2} sx={skeletonSx}>
      <Box>
        <Typography sx={{ ...T13, fontWeight: 600 }}>Tools</Typography>
        <Skeleton width={260} height={10} sx={{ mt: 0.75 }} />
        <Box sx={{ ...cardSx, mt: 1 }}>
          {[0, 1, 2].map((index) => (
            <Stack key={index} spacing={1} sx={rowSx(index === 0)}>
              <Stack
                direction="row"
                justifyContent="space-between"
                alignItems="center"
              >
                <Skeleton width={140} height={12} />
                <Skeleton width={48} height={12} />
              </Stack>
              <Skeleton width="80%" height={10} />
            </Stack>
          ))}
        </Box>
      </Box>
      {["Rules", "Cases"].map((title) => (
        <Box key={title}>
          <Typography sx={{ ...T13, fontWeight: 600 }}>{title}</Typography>
          <Skeleton width={200} height={10} sx={{ mt: 0.75 }} />
        </Box>
      ))}
    </Stack>
  );
}

export const ReviewSkeleton = withStockDensity(ReviewSkeletonBase);
