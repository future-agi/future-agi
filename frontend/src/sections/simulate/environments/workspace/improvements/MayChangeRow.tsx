import { useState } from "react";
import { Box, Chip, Link, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { agentDetailPath } from "src/sections/agent-playground/connected/detail/agentDetailTabs";
import { Row } from "./LaunchLimits";

export interface LaunchSurfaceOption {
  id: string;
  label: string;
  allowed: boolean;
  reason?: string | null;
}

export interface MayChangeRowProps {
  surfaces: LaunchSurfaceOption[];
  value: string[];
  onChange: (next: string[]) => void;
  modelMode?: "locked" | "approved" | null;
  modelVerifiable?: boolean;
  agentId?: string | null;
  onEditAgentRules?: () => void;
}

function formatSurfaceSummary(
  allowedSurfaces: LaunchSurfaceOption[],
  selectedIds: string[],
): string {
  const names = allowedSurfaces
    .filter((surface) => selectedIds.includes(surface.id))
    .map((surface) => surface.label);
  if (!names.length) return "Nothing";
  return names
    .map((name, idx) =>
      idx === 0 ? name : name.charAt(0).toLowerCase() + name.slice(1),
    )
    .join(", ");
}

/**
 * Launch "May change" row (Vel B1-B3): shows the agent's effective Constraints
 * in one line, lets the caller narrow surfaces for this Epoch only (never
 * widen, keeping >=1 on), and links directly to Edit agent rules.
 */
export default function MayChangeRow({
  surfaces,
  value,
  onChange,
  modelMode = "locked",
  modelVerifiable = true,
  agentId = null,
  onEditAgentRules,
}: MayChangeRowProps) {
  const [narrowOpen, setNarrowOpen] = useState(false);

  const allowedSurfaces = surfaces.filter((s) => s.allowed);
  const activeSet = new Set(value);
  const activeAllowed = allowedSurfaces.filter((s) => activeSet.has(s.id));
  const narrowed =
    allowedSurfaces.length > 0 && activeAllowed.length < allowedSurfaces.length;

  const modelPhrase = !modelVerifiable
    ? "Model lock: can't verify without tracing"
    : modelMode === "approved"
      ? "Model: approved list only"
      : "Model locked";
  const summaryLine = `${formatSurfaceSummary(allowedSurfaces, value)} · ${modelPhrase}`;

  const toggleSurface = (surfaceId: string) => {
    const isOn = activeSet.has(surfaceId);
    if (isOn) {
      // At least one surface stays on so the Epoch can search.
      if (activeAllowed.length <= 1) return;
      onChange(value.filter((id) => id !== surfaceId));
    } else {
      const next = allowedSurfaces
        .filter((s) => s.id === surfaceId || activeSet.has(s.id))
        .map((s) => s.id);
      onChange(next);
    }
  };

  return (
    <Row k="May change">
      <Typography
        sx={{ typography: "s2" }}
        data-testid="launch-may-change-line"
      >
        {summaryLine}
        {narrowed ? " · narrowed for this epoch" : ""}
        {allowedSurfaces.length > 1 && (
          <>
            {" · "}
            <Link
              component="button"
              type="button"
              underline="hover"
              onClick={() => setNarrowOpen((open) => !open)}
              aria-expanded={narrowOpen}
              data-testid="launch-narrow-toggle"
              sx={{
                typography: "s2",
                fontWeight: 500,
                verticalAlign: "baseline",
              }}
            >
              {narrowOpen ? "Hide" : "Narrow for this epoch"}
            </Link>
          </>
        )}
        {agentId && (
          <>
            {" · "}
            <Link
              component={RouterLink}
              href={agentDetailPath(agentId, "constraints")}
              onClick={onEditAgentRules}
              underline="hover"
              data-testid="launch-edit-agent-rules"
              sx={{
                typography: "s2",
                fontWeight: 500,
                verticalAlign: "baseline",
              }}
            >
              Edit agent rules
            </Link>
          </>
        )}
      </Typography>

      {narrowOpen && allowedSurfaces.length > 1 && (
        <Stack
          direction="row"
          spacing={0.75}
          flexWrap="wrap"
          useFlexGap
          alignItems="center"
          data-testid="launch-narrow-chips"
          sx={{ mt: 1 }}
        >
          {allowedSurfaces.map((surface) => {
            const on = activeSet.has(surface.id);
            const isLastRemaining = on && activeAllowed.length <= 1;
            return (
              <Chip
                key={surface.id}
                size="small"
                label={surface.label}
                variant={on ? "filled" : "outlined"}
                disabled={isLastRemaining}
                data-testid={`narrow-surface-chip-${surface.id}`}
                icon={
                  <Iconify
                    icon={
                      on
                        ? "solar:check-circle-linear"
                        : "solar:close-circle-linear"
                    }
                    width={14}
                  />
                }
                onClick={() => toggleSurface(surface.id)}
                sx={{
                  typography: "s3",
                  ...(!on && {
                    color: "text.disabled",
                    textDecoration: "line-through",
                  }),
                }}
              />
            );
          })}
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            Only this epoch. The agent&apos;s rules stay as they are.
          </Typography>
        </Stack>
      )}

      <Box sx={{ mt: 0.5 }}>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          Evaluators, hidden scenarios and frozen world inputs are never edited.
        </Typography>
      </Box>
    </Row>
  );
}
