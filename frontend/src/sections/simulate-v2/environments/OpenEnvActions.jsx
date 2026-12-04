import PropTypes from "prop-types";
import { useState } from "react";
import { Button, Stack } from "@mui/material";
import Iconify from "src/components/iconify";
import { OPEN_INTEREST, hostShortOf } from "./openInterest";

/*
  What a Discovered · Unsupported open environment offers instead of "Use
  with my agent": go to where it lives, or say you need it. Saying so only
  records interest; it never starts anything (catalogue CA-1).
*/
export default function OpenEnvActions({ entry, primary = false, onDone }) {
  const [said, setSaid] = useState(() => OPEN_INTEREST.has(entry.id));
  const host = entry.host;
  const stop = (fn) => (e) => {
    e.stopPropagation();
    fn?.(e);
  };
  return (
    <Stack direction="row" spacing={1} alignItems="center">
      <Button
        size="small"
        variant={primary ? "contained" : "outlined"}
        color={primary ? "primary" : "inherit"}
        component="a"
        href={host.url || "https://openreward.ai/environments"}
        target="_blank"
        rel="noopener noreferrer"
        onClick={stop()}
        endIcon={
          primary ? (
            <Iconify icon="solar:arrow-right-up-linear" width={16} />
          ) : undefined
        }
        sx={primary ? undefined : { color: "text.primary", borderColor: "divider" }}
      >
        {`View on ${hostShortOf(host)}`}
      </Button>
      <Button
        size="small"
        variant="outlined"
        disabled={said}
        onClick={stop(() => {
          OPEN_INTEREST.add(entry.id);
          setSaid(true);
          onDone?.();
        })}
        sx={{ color: "text.primary", borderColor: "divider" }}
      >
        {said ? "Thanks, noted" : "Tell us you need this"}
      </Button>
    </Stack>
  );
}
OpenEnvActions.propTypes = {
  entry: PropTypes.object.isRequired,
  primary: PropTypes.bool,
  onDone: PropTypes.func,
};
