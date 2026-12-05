import { useState } from "react";
import { Box, ButtonBase, Collapse, Link, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import SendTracesSetup from "src/sections/agent-playground/connected/detail/SendTracesSetup";

import StageFrame, { StatusTag } from "../components/StageFrame";
import type { RlCtx } from "../rlContext";
import { SEND_BACK_PATHS, type SendBackPath } from "../rlTraining.constants";

const COPY = Object.freeze({
  title: "What your trainer reports to Future AGI",
  send: "What you send",
  how: "How",
  lights: "What it lights up",
  status: "Status",
  setup: "Set up tracing for your trainer",
  seeExam: "See step 9",
  openExam: "Open step 9",
});

function Status({ status }: { status: SendBackPath["status"] }) {
  if (status === "see_exam") return <StatusBadge role="neutral" variant="badge" size="sm" dot={false} label={COPY.seeExam} />;
  return <StatusTag status={status} />;
}

/*
  What, if anything, the customer's trainer reports back. The first card is the
  point: grades need nothing. Each card has the same four lines, so the
  customer adds the others for a reason.
*/
export default function SendBackStage({ ctx }: { ctx: RlCtx }) {
  const [tracing, setTracing] = useState(false);
  return (
    <StageFrame stage="report" title={COPY.title} cli={ctx.cli} onNext={ctx.go} onTroubleshoot={ctx.troubleshoot}>
      <Box sx={{ display: "grid", gap: 1.5, gridTemplateColumns: { xs: "1fr", lg: "1fr 1fr" } }}>
        {SEND_BACK_PATHS.map((path, i) => (
          <Box
            key={path.id}
            data-testid={`rl-sendback-${path.id}`}
            sx={{
              border: "1px solid",
              borderColor: path.id === "grades" ? "status.success.fg" : "divider",
              borderRadius: "8px",
              p: 2,
              minWidth: 0,
              display: "flex",
              flexDirection: "column",
              gap: 1,
            }}
          >
            <Stack direction="row" spacing={1} alignItems="center">
              <Iconify icon={path.icon} width={18} sx={{ color: path.id === "grades" ? "status.success.fg" : "text.secondary" }} />
              <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                {i + 1}. {path.title}
              </Typography>
            </Stack>
            {[
              [COPY.send, path.send],
              [COPY.how, path.how],
              [COPY.lights, path.unlocks],
            ].map(([label, text]) => (
              <Box key={label} sx={{ display: "grid", gridTemplateColumns: "120px minmax(0, 1fr)", gap: 1 }}>
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{label}</Typography>
                <Typography sx={{ typography: "s1", color: "text.secondary", overflowWrap: "anywhere" }}>{text}</Typography>
              </Box>
            ))}
            <Box sx={{ display: "grid", gridTemplateColumns: "120px minmax(0, 1fr)", gap: 1, alignItems: "center" }}>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{COPY.status}</Typography>
              <Box>
                <Status status={path.status} />
              </Box>
            </Box>
            {path.id === "exam" && (
              <Link component="button" type="button" underline="hover" onClick={() => ctx.go("exam")} sx={{ typography: "s3", alignSelf: "flex-start" }}>
                {COPY.openExam}
              </Link>
            )}
            {path.id === "metrics" && (
              <Box>
                <ButtonBase onClick={() => setTracing((v) => !v)} aria-expanded={tracing} sx={{ gap: 0.5, borderRadius: "4px" }}>
                  <Iconify icon={tracing ? "solar:alt-arrow-up-linear" : "solar:alt-arrow-down-linear"} width={14} sx={{ color: "text.secondary" }} />
                  <Typography sx={{ typography: "s3", color: "text.secondary" }}>{COPY.setup}</Typography>
                </ButtonBase>
                <Collapse in={tracing} unmountOnExit>
                  <Box sx={{ mt: 1 }}>
                    {/* The app's own tracing setup, not a hand-written snippet. */}
                    <SendTracesSetup projectName={`${ctx.envName} RL training`} canEdit={ctx.canEdit} />
                  </Box>
                </Collapse>
              </Box>
            )}
          </Box>
        ))}
      </Box>
    </StageFrame>
  );
}
