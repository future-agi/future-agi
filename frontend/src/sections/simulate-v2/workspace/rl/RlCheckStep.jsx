import PropTypes from "prop-types";
import { Box, Button, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  baselineOf,
  baselinePatch,
  varyCheckOf,
  varyDoneOf,
  varyPatch,
  varyTextOf,
} from "../../_mock/rlRuns";
import { currentAgentVersion } from "../../_mock/versions";
import { KvRows, TextLink } from "./RlParts";
import { pctText } from "./rlFormat";

const OUTLINE = { color: "text.primary", borderColor: "divider" };

/*
  Check before training, both optional: the starting score on the test split
  (what the first trained version has to beat) and whether grades vary
  (a task that always passes or always fails teaches nothing).
*/
export default function RlCheckStep({
  env,
  envState,
  patch,
  onReviewSplit,
  onConnectAgent,
}) {
  const base = baselineOf(envState);
  /* Both checks play the environment's own agent. With none connected (the
     agent runs on the trainer's side), say why instead of a blank line. */
  const noAgent = !currentAgentVersion(envState);
  const NO_AGENT = "Needs an agent connected here · yours runs on your side";
  const vary = varyDoneOf(envState)
    ? varyTextOf(varyCheckOf(env, envState))
    : null;
  return (
    <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}>
      <KvRows
        keyWidth={180}
        rows={[
          {
            k: "Starting score on test",
            v: (
              <Typography
                sx={{
                  typography: "s2",
                  color: base ? "text.primary" : "text.tertiary",
                }}
              >
                {base
                  ? `${pctText(base.rate)} · ${base.passed}/${base.total} passed`
                  : noAgent
                    ? NO_AGENT
                    : "Not run yet"}
              </Typography>
            ),
            action: noAgent ? (
              <TextLink onClick={onConnectAgent}>Connect agent</TextLink>
            ) : (
              patch && (
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => patch(baselinePatch(env, envState))}
                  sx={OUTLINE}
                >
                  Run test split now
                </Button>
              )
            ),
          },
          {
            k: "Do grades vary?",
            v: vary ? (
              <>
                <Typography sx={{ typography: "s2" }}>{vary.line}</Typography>
                {vary.warning && (
                  <Typography
                    sx={{
                      typography: "s3",
                      color: "status.warning.fg",
                      display: "flex",
                      alignItems: "center",
                      gap: 0.5,
                    }}
                  >
                    <Iconify
                      icon="solar:danger-triangle-linear"
                      width={14}
                      sx={{ flexShrink: 0 }}
                    />
                    {vary.warning}
                  </Typography>
                )}
              </>
            ) : (
              <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
                {noAgent ? NO_AGENT : "3 tasks, 3 tries each"}
              </Typography>
            ),
            action: (
              <>
                {vary?.warning && (
                  <TextLink onClick={onReviewSplit}>Review split</TextLink>
                )}
                {patch && !noAgent && (
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={() => patch(varyPatch())}
                    sx={OUTLINE}
                  >
                    Check 3 tasks
                  </Button>
                )}
              </>
            ),
          },
        ]}
      />
    </Box>
  );
}
RlCheckStep.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  /* Null for a read-only viewer: no checks. */
  patch: PropTypes.func,
  onReviewSplit: PropTypes.func.isRequired,
  onConnectAgent: PropTypes.func,
};
