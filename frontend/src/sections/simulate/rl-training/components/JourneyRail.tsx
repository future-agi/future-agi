import { Box, ButtonBase, Stack, Tooltip, Typography } from "@mui/material";

import Iconify from "src/components/iconify";

import {
  RL_COPY,
  RL_STAGES,
  RL_ZONES,
  type RlStageId,
  type RlZone,
} from "../rlTraining.constants";

interface JourneyRailProps {
  current?: RlStageId | null;
  done?: Partial<Record<RlStageId, boolean>>;
  onSelect?: (stage: RlStageId) => void;
  // A read-only strip for the RL training page: the zones and stage names only.
  compact?: boolean;
}

const ZONE_ORDER: RlZone[] = ["platform", "code", "back"];

/*
  The RL journey on one line: nine steps, grouped under three zone captions
  (in Future AGI, in your terminal, back in Future AGI). The terminal group's
  caption is drawn apart (dashed bracket, terminal icon) because it is the one
  place the user leaves this app; that is how the stepper answers "when do I
  move to the terminal" without a word of explanation.
*/
export default function JourneyRail({
  current = null,
  done = {},
  onSelect,
  compact = false,
}: JourneyRailProps) {
  let n = 0;
  return (
    <Box
      component="nav"
      aria-label="RL training journey"
      sx={{ display: "flex", flexWrap: "wrap", alignItems: "flex-start", columnGap: 1.5, rowGap: 1 }}
    >
      {ZONE_ORDER.map((zone, zi) => {
        const meta = RL_ZONES[zone];
        const stages = RL_STAGES.filter((s) => s.zone === zone);
        const away = zone === "code";
        return (
          <Stack key={zone} direction="row" spacing={1.5} alignItems="flex-start" sx={{ minWidth: 0 }}>
            {zi > 0 && <Iconify icon="solar:alt-arrow-right-linear" width={14} sx={{ color: "text.disabled", mt: "8px" }} />}
            <Box data-zone={zone} sx={{ minWidth: 0 }}>
              <Stack direction="row" spacing={0.25} sx={{ flexWrap: "wrap", rowGap: 0.5 }}>
                {stages.map((stage) => {
                  n += 1;
                  const isCurrent = stage.id === current;
                  const isDone = Boolean(done[stage.id]);
                  const marker = isDone ? (
                    <Iconify icon="solar:check-circle-bold" width={16} sx={{ color: "status.success.fg" }} />
                  ) : (
                    <Box
                      component="span"
                      sx={{
                        width: 16,
                        height: 16,
                        borderRadius: "50%",
                        border: "1px solid",
                        borderColor: isCurrent ? "primary.main" : "divider",
                        color: isCurrent ? "primary.main" : "text.tertiary",
                        display: "inline-grid",
                        placeItems: "center",
                        typography: "s3",
                        lineHeight: 1,
                        flexShrink: 0,
                      }}
                    >
                      {n}
                    </Box>
                  );
                  const chip = (
                    <ButtonBase
                      key={stage.id}
                      disabled={!onSelect}
                      onClick={() => onSelect?.(stage.id)}
                      aria-current={isCurrent ? "step" : undefined}
                      data-testid={`rl-stage-${stage.id}`}
                      data-done={isDone ? "true" : undefined}
                      sx={{
                        gap: 0.75,
                        px: 0.75,
                        py: 0.5,
                        borderRadius: "6px",
                        border: "1px solid",
                        borderColor: isCurrent ? "primary.main" : "transparent",
                        bgcolor: isCurrent ? "action.selected" : "transparent",
                        "&:hover": onSelect ? { bgcolor: "action.hover" } : undefined,
                        "&.Mui-disabled": { opacity: 1 },
                      }}
                    >
                      {marker}
                      <Typography
                        component="span"
                        noWrap
                        sx={{
                          typography: "s1",
                          fontWeight: isCurrent ? 600 : 400,
                          color: isCurrent || isDone ? "text.primary" : "text.secondary",
                        }}
                      >
                        {stage.label}
                      </Typography>
                    </ButtonBase>
                  );
                  return compact || !onSelect ? (
                    chip
                  ) : (
                    <Tooltip key={stage.id} title={isCurrent ? `${RL_COPY.current}. ${stage.question}` : stage.question} arrow enterDelay={300}>
                      {chip}
                    </Tooltip>
                  );
                })}
              </Stack>
              <Stack
                direction="row"
                spacing={0.5}
                alignItems="center"
                sx={{
                  mt: 0.5,
                  pt: 0.5,
                  mx: 0.75,
                  borderTop: "1px",
                  borderTopStyle: away ? "dashed" : "solid",
                  borderColor: away ? "text.disabled" : "divider",
                }}
              >
                <Iconify icon={meta.icon} width={12} sx={{ color: away ? "text.primary" : "text.tertiary", flexShrink: 0 }} />
                <Typography sx={{ typography: "s3", fontWeight: away ? 600 : 400, color: away ? "text.primary" : "text.tertiary", whiteSpace: "nowrap" }}>
                  {meta.label}
                </Typography>
              </Stack>
            </Box>
          </Stack>
        );
      })}
    </Box>
  );
}
