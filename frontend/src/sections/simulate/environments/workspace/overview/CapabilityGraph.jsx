import PropTypes from "prop-types";
import { useState } from "react";
import { useTheme } from "@mui/material/styles";
import {
  Box,
  Button,
  ButtonBase,
  Collapse,
  Stack,
  Typography,
  Tab,
} from "@mui/material";
import { SegmentedTabs } from "src/components/tabs/tabs";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { contractFor } from "src/api/simulate-environments/_fixtures/contract";
import { ENV_SHAPE, ENV_STATE_SHAPE } from "./overview.constants";
import SectionCard from "../../components/SectionCard";

/**
 * The capability graph.
 *
 * The same facts the contract lists, drawn as what they actually are: one agent,
 * four kinds of thing hanging off it — Tools, Flows, Personas, Guardrails.
 *
 * A backed env passes real §6 data through `data` (tools names, real_use_cases,
 * world.personas names, hard_constraints); a branch with nothing in it is left
 * out rather than drawn empty or filled with a fixture stand-in. Without
 * `data` (a non-backed template/fork) it derives from the env + contract fixture.
 *
 * Plain SVG on purpose. MUI's Box routes width/height through the style system
 * and mangles SVG geometry.
 */
const BRANCHES = [
  {
    id: "tools",
    label: "Tools",
    dataIndex: 0,
    icon: "solar:settings-minimalistic-linear",
  },
  { id: "flows", label: "Flows", dataIndex: 1, icon: "solar:route-linear" },
  {
    id: "personas",
    label: "Personas",
    dataIndex: 2,
    icon: "solar:users-group-rounded-linear",
  },
  {
    id: "guardrails",
    label: "Guardrails",
    dataIndex: 3,
    icon: "solar:shield-check-linear",
  },
];

// How many leaves a branch shows in the "All" view before it collapses to a
// "+N more" affordance. Focusing a single branch (the tab, or clicking "+N
// more") lifts the cap and shows every item.
const MAX_LEAVES = 5;

const focusRing = {
  "&:focus-visible": {
    outline: "2px solid",
    outlineColor: "primary.main",
    outlineOffset: "2px",
    borderRadius: "4px",
  },
};

export default function CapabilityGraph({
  env,
  envState,
  data,
  defaultOpen = false,
}) {
  const theme = useTheme();
  const [focus, setFocus] = useState(null);
  // The graph is one more view of the same tools, so it stays folded until
  // asked for.
  const [open, setOpen] = useState(defaultOpen);
  // The card stays built until its close animation ends, and isn't built while folded.
  const [cardBuilt, setCardBuilt] = useState(defaultOpen);
  const contract = contractFor(env);

  // Non-backed fallback: personas derived from scenario personas (deduped).
  const personaNames = (() => {
    const seen = new Map();
    (envState?.scenarios || []).forEach((s) => {
      if (!s.persona) return;
      const key = s.persona.slug || s.persona.name;
      if (!seen.has(key)) seen.set(key, s.persona.name);
    });
    return [...seen.values()];
  })();

  // Real §6 data when the caller passes it; otherwise the fixture derivation.
  const branchData = data || {
    tools: (env.tools || []).map((t) => t.name),
    flows: (contract.useCases || []).map((u) =>
      u
        .replace(/ using .*/, "")
        .replace(/^Refuse the request that would break: /, "Refuse: "),
    ),
    personas: personaNames,
    guardrails: contract.hardRules || [],
  };

  const branches = BRANCHES.map((b) => ({
    ...b,
    color: theme.palette.data[b.dataIndex],
    items: branchData[b.id] || [],
  })).filter((b) => b.items.length > 0);
  const focused = branches.some((b) => b.id === focus) ? focus : null;
  const shown = focused ? branches.filter((b) => b.id === focused) : branches;
  // The focused tab shows its branch in full; the "All" view caps each branch at
  // MAX_LEAVES and surfaces the rest in a hover tooltip on "+N more" — no click,
  // so the user is never moved off the view they're on.
  const cap = focused ? Infinity : MAX_LEAVES;

  // geometry
  const rowH = 22;
  const headH = 34;
  const gap = 26;
  const colX = 250;
  const leafX = 400;
  const rowsFor = (b) => {
    const visible = Math.min(b.items.length, cap);
    return visible + (b.items.length > cap ? 1 : 0);
  };
  const heights = shown.map((b) => headH + rowsFor(b) * rowH);
  const totalH = heights.reduce((a, h) => a + h, 0) + gap * (shown.length - 1);
  const H = Math.max(260, totalH + 40);
  const W = 900;
  const agentY = H / 2;

  let cursor = 20;
  const placed = shown.map((b, i) => {
    const h = heights[i];
    const top = cursor;
    cursor += h + gap;
    return { ...b, top, h, hubY: top + headH / 2 };
  });

  const line = theme.palette.divider;
  const dim = theme.palette.text.secondary;
  const strong = theme.palette.text.primary;
  const medium = theme.typography.fontWeightMedium;

  if (!branches.length) return null;

  const folded = (
    <ButtonBase
      onClick={() => {
        setCardBuilt(true);
        setOpen(true);
      }}
      aria-expanded={false}
      sx={{
        ...focusRing,
        width: "100%",
        justifyContent: "flex-start",
        gap: 1,
        px: 2,
        py: 1.25,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        "&:hover": { bgcolor: "action.hover" },
      }}
    >
      <Iconify
        icon="solar:graph-new-linear"
        width={16}
        sx={{ color: "text.tertiary" }}
      />
      <Typography sx={{ typography: "s2", fontWeight: 600 }}>
        Capability graph
      </Typography>
      <Typography
        sx={{
          typography: "s3",
          color: "text.tertiary",
          flex: 1,
          textAlign: "left",
        }}
      >
        Tools, flows, personas and guardrails as one picture
      </Typography>
      <Iconify
        icon="solar:alt-arrow-down-linear"
        width={14}
        sx={{ color: "text.tertiary" }}
      />
    </ButtonBase>
  );

  return (
    <Box>
      <Collapse in={!open} unmountOnExit>
        {folded}
      </Collapse>
      <Collapse in={open} onExited={() => setCardBuilt(false)}>
        {cardBuilt && (
          <>
            <SectionCard
              roomy
              title="Capability graph"
              subtitle="Everything read from your agent, as one object rather than four lists"
              action={
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={1}
                  sx={{ flexShrink: 0 }}
                >
                  <SegmentedTabs
                    value={focused || "all"}
                    onChange={(_, v) => setFocus(v === "all" ? null : v)}
                    variant="scrollable"
                    scrollButtons={false}
                  >
                    <Tab value="all" label="All" />
                    {branches.map((b) => (
                      <Tab key={b.id} value={b.id} label={b.label} />
                    ))}
                  </SegmentedTabs>
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={() => setOpen(false)}
                    startIcon={
                      <Iconify icon="solar:alt-arrow-up-linear" width={14} />
                    }
                    sx={{ color: "text.primary", borderColor: "divider" }}
                  >
                    Hide
                  </Button>
                </Stack>
              }
            >
              <Box sx={{ p: 2.5, overflowX: "auto" }}>
                <svg
                  width={W}
                  height={H}
                  viewBox={`0 0 ${W} ${H}`}
                  style={{ maxWidth: "100%", height: "auto", display: "block" }}
                >
                  {placed.map((b) => (
                    <path
                      key={`e-${b.id}`}
                      d={`M 150 ${agentY} C 200 ${agentY}, ${colX - 60} ${b.hubY}, ${colX - 10} ${b.hubY}`}
                      fill="none"
                      stroke={b.color}
                      strokeOpacity={0.5}
                      strokeWidth={1.5}
                    />
                  ))}

                  <rect
                    x={16}
                    y={agentY - 21}
                    width={134}
                    height={42}
                    rx={8}
                    fill={theme.palette.action.selected}
                    stroke={theme.palette.divider}
                    strokeWidth={1}
                  />
                  <text
                    x={83}
                    y={agentY - 3}
                    textAnchor="middle"
                    fill={strong}
                    fontSize={12}
                    fontWeight={medium}
                  >
                    {env.name.length > 18
                      ? `${env.name.slice(0, 17)}…`
                      : env.name}
                  </text>
                  <text
                    x={83}
                    y={agentY + 12}
                    textAnchor="middle"
                    fill={dim}
                    fontSize={11}
                  >
                    read from your agent
                  </text>

                  {placed.map((b) => {
                    const leaves = b.items.slice(0, cap);
                    const hidden = b.items.slice(cap);
                    return (
                      <g key={b.id}>
                        <rect
                          x={colX - 10}
                          y={b.top}
                          width={130}
                          height={headH - 6}
                          rx={6}
                          fill={theme.palette.background.neutral}
                          stroke={b.color}
                          strokeOpacity={0.45}
                          strokeWidth={1}
                        />
                        <text
                          x={colX + 2}
                          y={b.top + 18}
                          fill={b.color}
                          fontSize={11}
                          fontWeight={medium}
                        >
                          {b.label}
                        </text>
                        <text
                          x={colX + 112}
                          y={b.top + 18}
                          textAnchor="end"
                          fill={b.color}
                          fontSize={11}
                          fontWeight={medium}
                        >
                          {b.items.length}
                        </text>

                        {leaves.map((item, j) => {
                          const y = b.top + headH + j * rowH + 8;
                          return (
                            <g key={item}>
                              <path
                                d={`M ${colX + 120} ${b.hubY} C ${colX + 160} ${b.hubY}, ${leafX - 30} ${y}, ${leafX - 6} ${y}`}
                                fill="none"
                                stroke={line}
                                strokeWidth={1}
                              />
                              <circle
                                cx={leafX - 3}
                                cy={y}
                                r={2.5}
                                fill={b.color}
                                fillOpacity={0.8}
                              />
                              <text
                                x={leafX + 8}
                                y={y + 4}
                                fill={dim}
                                fontSize={11}
                                fontFamily={
                                  b.id === "tools"
                                    ? "ui-monospace, Menlo, monospace"
                                    : "inherit"
                                }
                              >
                                {item.length > 74
                                  ? `${item.slice(0, 73)}…`
                                  : item}
                                {item.length > 74 && <title>{item}</title>}
                              </text>
                            </g>
                          );
                        })}

                        {hidden.length > 0 && (
                          <CustomTooltip
                            show
                            arrow
                            size="small"
                            placement="right"
                            title={
                              <Box
                                sx={{
                                  maxWidth: 320,
                                  maxHeight: 280,
                                  overflowY: "auto",
                                }}
                              >
                                {hidden.map((item) => (
                                  <Stack
                                    key={item}
                                    direction="row"
                                    spacing={0.75}
                                    sx={{ py: 0.125 }}
                                  >
                                    <Box
                                      component="span"
                                      sx={{
                                        color: b.color,
                                        flexShrink: 0,
                                        lineHeight: 1.55,
                                      }}
                                    >
                                      •
                                    </Box>
                                    <Typography
                                      sx={{
                                        typography: "s3",
                                        fontFamily:
                                          b.id === "tools"
                                            ? "ui-monospace, Menlo, monospace"
                                            : "inherit",
                                      }}
                                    >
                                      {item}
                                    </Typography>
                                  </Stack>
                                ))}
                              </Box>
                            }
                          >
                            <text
                              x={leafX + 8}
                              y={b.top + headH + leaves.length * rowH + 12}
                              fill={b.color}
                              fontSize={11}
                              fontWeight={medium}
                              style={{ cursor: "default" }}
                            >
                              + {hidden.length} more
                            </text>
                          </CustomTooltip>
                        )}
                      </g>
                    );
                  })}
                </svg>
              </Box>

              <Stack
                direction="row"
                spacing={1.25}
                alignItems="center"
                sx={{
                  px: 1.5,
                  py: 1,
                  borderTop: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Iconify
                  icon="solar:info-circle-linear"
                  width={15}
                  sx={{ color: "text.subtitle", flexShrink: 0 }}
                />
                <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                  Tools and guardrails are read from the source. Flows are
                  derived from them. Personas are the callers the agent serves.
                </Typography>
              </Stack>
            </SectionCard>
            <ButtonBase
              onClick={() => setOpen(false)}
              aria-expanded
              sx={{
                ...focusRing,
                mt: 0.75,
                px: 0.5,
                typography: "s3",
                fontWeight: "fontWeightMedium",
                color: "text.secondary",
                borderRadius: 0.5,
                "&:hover": { color: "text.primary" },
              }}
            >
              Hide capability graph
            </ButtonBase>
          </>
        )}
      </Collapse>
    </Box>
  );
}

CapabilityGraph.propTypes = {
  env: ENV_SHAPE.isRequired,
  envState: ENV_STATE_SHAPE,
  // Real §6 branch data for a backed env: { tools[], flows[], personas[],
  // guardrails[] }. Omitted for a non-backed env (uses the fixture derivation).
  data: PropTypes.shape({
    tools: PropTypes.arrayOf(PropTypes.string),
    flows: PropTypes.arrayOf(PropTypes.string),
    personas: PropTypes.arrayOf(PropTypes.string),
    guardrails: PropTypes.arrayOf(PropTypes.string),
  }),
  // Open on first render (tests); the tab starts it folded.
  defaultOpen: PropTypes.bool,
};
