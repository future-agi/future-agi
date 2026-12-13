import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  Collapse,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { COMPARE_COPY } from "../../workspace.constants";
import { compareRunName } from "./compareCells";

/**
 * Must-pass cases the baseline didn't fail and a compared run does: a red
 * banner above the comparison, the cases listed behind Show. Nothing when
 * no run regressed one.
 */
export default function MustPassBanner({ runs }) {
  const [open, setOpen] = useState(false);
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const baseline = runs.find((run) => run.isBaseline) ?? runs[0];
  const held = new Set(baseline?.mustPassFailed ?? []);
  const regressed = new Map();
  runs
    .filter((run) => run !== baseline)
    .forEach((run) =>
      (run.mustPassFailed ?? [])
        .filter((name) => !held.has(name))
        .forEach((name) =>
          regressed.set(name, [
            ...(regressed.get(name) ?? []),
            compareRunName(run),
          ]),
        ),
    );
  if (!regressed.size) return null;
  return (
    <Box
      sx={{
        flexShrink: 0,
        border: "1px solid",
        borderColor: "status.danger.border",
        bgcolor: "status.danger.bg",
        borderRadius: "8px",
        px: 1.5,
        py: 1,
      }}
    >
      <Stack direction="row" alignItems="center" spacing={1}>
        <Iconify
          icon="solar:danger-triangle-linear"
          width={16}
          sx={{ color: "status.danger.fg", flexShrink: 0 }}
        />
        <Typography sx={{ typography: "s1", flex: 1, minWidth: 0 }}>
          <Box
            component="span"
            sx={{ color: "status.danger.fg", fontWeight: "fontWeightSemiBold" }}
          >
            {COMPARE_COPY.mustPassRegressed(regressed.size)}
          </Box>
          {COMPARE_COPY.mustPassRegressedTail(regressed.size)}
        </Typography>
        <Button
          size="small"
          variant="outlined"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
          sx={{ bgcolor: "background.paper", flexShrink: 0 }}
        >
          {open ? COMPARE_COPY.hide : COMPARE_COPY.show}
        </Button>
      </Stack>
      <Collapse in={open} timeout={reduceMotion ? 0 : "auto"} unmountOnExit>
        <Stack spacing={0.5} sx={{ pt: 1, pl: 3 }}>
          {[...regressed].map(([name, ordinals]) => (
            <Stack key={name} direction="row" spacing={1} alignItems="center">
              <Iconify
                icon="solar:close-linear"
                width={14}
                sx={{ color: "status.danger.fg", flexShrink: 0 }}
              />
              <Typography noWrap title={name} sx={{ typography: "s2" }}>
                {name}
              </Typography>
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.secondary",
                  flexShrink: 0,
                }}
              >
                {COMPARE_COPY.mustPassFailsIn(ordinals)}
              </Typography>
            </Stack>
          ))}
        </Stack>
      </Collapse>
    </Box>
  );
}
MustPassBanner.propTypes = {
  runs: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      ordinal: PropTypes.number,
      checkLabel: PropTypes.string,
      isBaseline: PropTypes.bool,
      mustPassFailed: PropTypes.arrayOf(PropTypes.string),
    }),
  ).isRequired,
};
