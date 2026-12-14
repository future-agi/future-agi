import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Skeleton,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import { useRlAccess } from "src/api/rl-training/rlAccess";
import RlHelpDrawer, { RlLoadError } from "./RlHelpDrawer";
import { RL_HELP_COPY } from "./rl.constants";

const COPY = RL_HELP_COPY.grading;
const GRADE_COLOR = {
  pass: "status.success.fg",
  fail: "status.danger.fg",
  unscored: "text.tertiary",
};

function Line({ label, last = false, children }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      sx={{
        px: 1.5,
        py: 1,
        minHeight: 36,
        borderBottom: last ? 0 : 1,
        borderColor: "divider",
      }}
    >
      <Typography
        sx={{
          typography: "s2",
          color: "text.secondary",
          width: 200,
          flexShrink: 0,
        }}
      >
        {label}
      </Typography>
      <Typography
        component="div"
        sx={{ typography: "s2", minWidth: 0, overflowWrap: "anywhere" }}
      >
        {children}
      </Typography>
    </Stack>
  );
}
Line.propTypes = {
  label: PropTypes.string.isRequired,
  last: PropTypes.bool,
  children: PropTypes.node,
};

const Muted = ({ children }) => (
  <Box component="span" sx={{ color: "text.secondary" }}>
    {children}
  </Box>
);
Muted.propTypes = { children: PropTypes.node };

const bar = (width) => (
  <Skeleton
    variant="rounded"
    width={width}
    height={12}
    sx={{ bgcolor: "divider" }}
  />
);

// How grading works: what one attempt's grade and reward look like as a pass, a fail
// and not scored. The rules an attempt checks have no read yet, so none are listed.
export default function RlGradingDrawer({ envId, open, onClose }) {
  const [mode, setMode] = useState("pass");
  const access = useRlAccess(envId, { enabled: open });
  const sample = COPY[mode];

  let body;
  if (access.isLoadingError) {
    body = (
      <RlLoadError title={COPY.loadError} onRetry={() => access.refetch()} />
    );
  } else if (access.data && !access.data.locked) {
    body = (
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {COPY.notLocked}
      </Typography>
    );
  } else {
    const version = access.data?.lock?.rewardVersion;
    body = (
      <>
        <ToggleButtonGroup
          exclusive
          size="small"
          value={mode}
          onChange={(_, next) => next && setMode(next)}
          sx={{ mb: 2 }}
        >
          {COPY.samples.map((one) => (
            <ToggleButton key={one.id} value={one.id} sx={{ px: 1.5 }}>
              {one.label}
            </ToggleButton>
          ))}
        </ToggleButtonGroup>
        <Box
          data-testid={access.data ? undefined : "rl-grading-skeleton"}
          sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}
        >
          <Line label={COPY.grade}>
            {access.data ? (
              <>
                <Box
                  component="span"
                  sx={{
                    color: GRADE_COLOR[mode],
                    fontWeight: "fontWeightSemiBold",
                  }}
                >
                  {sample.grade}
                </Box>
                <Muted>{` · ${sample.why}`}</Muted>
              </>
            ) : (
              bar(220)
            )}
          </Line>
          <Line label={COPY.reward} last>
            {access.data ? (
              <>
                <Box component="span" sx={{ fontWeight: "fontWeightSemiBold" }}>
                  {sample.reward}
                </Box>
                <Muted>{` · ${sample.detail(version)}`}</Muted>
              </>
            ) : (
              bar(280)
            )}
          </Line>
        </Box>
      </>
    );
  }

  return (
    <RlHelpDrawer
      open={open}
      onClose={onClose}
      title={COPY.title}
      subtitle={COPY.subtitle}
      footer={
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {COPY.footer}
        </Typography>
      }
    >
      {body}
    </RlHelpDrawer>
  );
}
RlGradingDrawer.propTypes = {
  envId: PropTypes.string.isRequired,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
};
