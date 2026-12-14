import { useState } from "react";
import { Box, ButtonBase, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import type { AgentFixRunDetailApi } from "src/generated/api-contracts/api.schemas";

import EngineText from "./EngineText";
import { diagnosisCauses } from "./fixRunView";

// What the diagnosis found, on a finished epoch: one folded line that opens to
// every cause. The design shows it only while the epoch runs; this keeps it.
// A failed epoch's diagnosis is from before it stopped, so it says so: beside
// "not your agent" it must never read as the current finding.
export default function FinishedDiagnosis({
  fix,
  embedded = false,
}: {
  fix: AgentFixRunDetailApi;
  embedded?: boolean;
}) {
  const [open, setOpen] = useState(false);
  if (!fix.diagnosis) return null;
  const failed = fix.state === "failed";
  const causes: string[] = diagnosisCauses(fix);
  const line = { typography: "s1", color: "text.secondary" };
  if (!causes.length) {
    // Nothing found before it failed: nothing to say.
    if (failed) return null;
    return (
      <Typography
        data-testid="finished-diagnosis"
        sx={{ ...line, ...(embedded ? {} : { mb: 2 }) }}
      >
        The diagnosis named no single cause, so the candidates started from the
        failures.
      </Typography>
    );
  }
  return (
    <Box
      data-testid="finished-diagnosis"
      sx={{ ...(embedded ? {} : { mb: 2 }), minWidth: 0 }}
    >
      <ButtonBase
        aria-expanded={open}
        onClick={() => setOpen((o) => !o)}
        sx={{ gap: 1.5, maxWidth: 1, justifyContent: "flex-start" }}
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
        <Typography sx={{ typography: "s1", fontWeight: 500, flexShrink: 0 }}>
          {failed ? "Diagnosis before it stopped" : "Diagnosis"}
        </Typography>
        {/* The summary only while folded: open, the list says it all. */}
        {!open && (
          <>
            <Typography noWrap sx={{ ...line, minWidth: 0 }}>
              <EngineText text={causes[0]} />
            </Typography>
            {causes.length > 1 && (
              <Typography
                sx={{ typography: "s1", color: "text.tertiary", flexShrink: 0 }}
              >
                {` · ${causes.length - 1} more`}
              </Typography>
            )}
          </>
        )}
      </ButtonBase>
      {open &&
        (causes.length >= 2 ? (
          <Stack
            component="ol"
            spacing={0.5}
            sx={{ mt: 0.75, mb: 0, pl: 2.5, maxWidth: 720 }}
          >
            {causes.map((cause, i) => (
              // Two causes can read the same; the list never reorders.
              // eslint-disable-next-line react/no-array-index-key
              <Box component="li" key={i} sx={line}>
                <EngineText text={cause} />
              </Box>
            ))}
          </Stack>
        ) : (
          <Box sx={{ mt: 0.75, pl: 2.5, maxWidth: 720 }}>
            <Typography sx={line}>
              <EngineText text={causes[0]} />
            </Typography>
          </Box>
        ))}
    </Box>
  );
}
