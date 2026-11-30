import PropTypes from "prop-types";
import { Stack, Tooltip, Typography } from "@mui/material";
import {
  clickable,
  focusRing,
} from "src/sections/simulate-v2/components/clickable";

/* "{Name} · N {things}" — the label on a list's group row. No band fill;
   the name is a link to what the group is, the count quiet beside it.
   Error Feed groups issues by project with it; Epochs groups by environment. */
export default function GroupHeaderLabel({
  name,
  count,
  noun,
  openHint,
  onOpen,
}) {
  const [one, many] = noun;
  return (
    <Stack direction="row" alignItems="baseline" gap={0.75}>
      <Tooltip describeChild arrow placement="top-start" title={openHint}>
        <Typography
          component="span"
          {...clickable(onOpen, { role: "link" })}
          sx={{
            ...focusRing,
            typography: "s2",
            fontWeight: 500,
            color: "text.primary",
            cursor: "pointer",
            "&:hover": { textDecoration: "underline" },
          }}
        >
          {name}
        </Typography>
      </Tooltip>
      <Typography
        component="span"
        sx={{
          typography: "s3",
          color: "text.tertiary",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {`· ${count} ${count === 1 ? one : many}`}
      </Typography>
    </Stack>
  );
}
GroupHeaderLabel.propTypes = {
  name: PropTypes.string,
  count: PropTypes.number,
  noun: PropTypes.arrayOf(PropTypes.string).isRequired,
  openHint: PropTypes.string,
  onOpen: PropTypes.func,
};
