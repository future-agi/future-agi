import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";
import { ACTORS_COPY } from "./actors.constants";
import { MONO } from "./ActorSentence";

const C = ACTORS_COPY.worldActors.inScenarios;
// The tooltip stays this tall however many scenarios there are; the list scrolls under its heading.
const TIP = {
  maxWidth: 480,
  maxHeight: 300,
  display: "flex",
  flexDirection: "column",
};

// "<name> is in N scenarios. <then>", with the scenario keys in a tooltip on the count.
export default function InScenarios({ name, names, then }) {
  const list = (
    <Stack sx={{ minHeight: 0 }}>
      <Typography sx={{ typography: "s1", fontWeight: 600, mb: 0.5 }}>
        {C.tipTitle(name)}
      </Typography>
      <Box
        component="ul"
        sx={{
          overflow: "auto",
          minHeight: 0,
          m: 0,
          pl: 2,
          listStyleType: "disc",
        }}
      >
        {names.map((one) => (
          <Box
            component="li"
            key={one}
            sx={{ typography: "s3", fontFamily: MONO, py: 0.25 }}
          >
            {one}
          </Box>
        ))}
      </Box>
    </Stack>
  );
  return (
    <>
      {C.lead(name)}
      <Tooltip
        arrow
        title={list}
        // A heading and a list: the hover card's panel surface, not the inverse plain tooltip.
        classes={{ tooltip: "ds-hovercard" }}
        slotProps={{ tooltip: { sx: TIP } }}
      >
        <Box
          component="span"
          tabIndex={0}
          sx={{ textDecoration: "underline dotted", cursor: "help" }}
        >
          {C.count(names.length)}
        </Box>
      </Tooltip>
      {`. ${C[then](name, names.length)}`}
    </>
  );
}

InScenarios.propTypes = {
  name: PropTypes.string.isRequired,
  names: PropTypes.arrayOf(PropTypes.string).isRequired,
  then: PropTypes.oneOf(["remove", "rejoin"]).isRequired,
};
