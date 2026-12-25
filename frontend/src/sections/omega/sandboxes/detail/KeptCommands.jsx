import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import { describeOutcome } from "../lib/execOutput";
import { formatExactTime, formatMs, timeAgo } from "../lib/format";
import useNow from "../lib/useNow";

const FEW = 5;

/** How a kept command stands, in the words of the output's header. */
function standOf(command) {
  if (command.state === "running") return "Running…";
  const words = describeOutcome({ status: "done", outcome: command });
  return typeof command.durationMs === "number"
    ? `${words} · ${formatMs(command.durationMs)}`
    : words;
}

/**
 * The commands that the sandbox keeps, apart from the one that is shown: those
 * that still run, and those of the last day with their output.
 */
export default function KeptCommands({ commands, shown, canOpen, onOpen }) {
  const [all, setAll] = useState(false);
  useNow(30_000);
  const others = commands.filter(({ execId }) => execId !== shown);
  if (others.length === 0) return null;
  const listed = all ? others : others.slice(0, FEW);
  return (
    <Box data-testid="kept-commands" sx={{ minWidth: 0 }}>
      <Typography typography="s2" fontWeight="fontWeightMedium">
        {shown ? "Other commands" : "Commands"} kept here: the last 100, for up
        to 24 hours
      </Typography>
      <Box component="ul" sx={{ m: 0, p: 0, listStyle: "none" }}>
        {listed.map((command) => (
          <Box
            component="li"
            key={command.execId}
            data-testid="kept-command"
            sx={{
              display: "flex",
              flexWrap: "wrap",
              alignItems: "center",
              columnGap: 1.5,
              py: 0.5,
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            <Typography
              typography="s2"
              title={command.command}
              sx={{
                flex: "1 1 200px",
                minWidth: 0,
                fontFamily: "monospace",
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
              }}
            >
              $ {command.command}
            </Typography>
            <Typography
              typography="s2"
              color="text.secondary"
              title={formatExactTime(command.startedAt)}
            >
              {standOf(command)} · {timeAgo(command.startedAt)}
            </Typography>
            <Button
              size="small"
              color="inherit"
              disabled={!canOpen}
              onClick={() => onOpen(command)}
              aria-label={`Show the output of ${command.command}`}
              data-testid="kept-command-open"
            >
              Show output
            </Button>
          </Box>
        ))}
      </Box>
      {others.length > FEW && (
        <Button
          size="small"
          color="inherit"
          onClick={() => setAll((before) => !before)}
          data-testid="kept-commands-all"
        >
          {all ? "Show fewer" : `Show all ${others.length}`}
        </Button>
      )}
    </Box>
  );
}

KeptCommands.propTypes = {
  commands: PropTypes.arrayOf(PropTypes.object).isRequired,
  shown: PropTypes.string,
  canOpen: PropTypes.bool.isRequired,
  onOpen: PropTypes.func.isRequired,
};
