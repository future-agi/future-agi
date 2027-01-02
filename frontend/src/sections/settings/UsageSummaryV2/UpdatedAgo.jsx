import { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Fade, Typography } from "@mui/material";
import { formatDistanceStrict } from "date-fns";

const TICK_MS = 5000;
const MINUTE_MS = 60000;

export default function UpdatedAgo({ at, announce = false }) {
  const [now, setNow] = useState(Date.now);

  useEffect(() => {
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), TICK_MS);
    return () => clearInterval(timer);
  }, [at]);

  const isFresh = now - at < MINUTE_MS;
  const ago = isFresh
    ? "just now"
    : formatDistanceStrict(at, now, {
        addSuffix: true,
        roundingMethod: "floor",
      });

  return (
    <Fade in appear>
      <Typography
        variant="caption"
        color="text.secondary"
        noWrap
        aria-live={announce && isFresh ? "polite" : "off"}
      >
        {`Updated ${ago}`}
      </Typography>
    </Fade>
  );
}

UpdatedAgo.propTypes = {
  at: PropTypes.number.isRequired,
  announce: PropTypes.bool,
};
