import React from "react";
import PropTypes from "prop-types";
import { Box, Chip, Link, Stack, Typography } from "@mui/material";

// What a release's marker says it shipped: its notes, and the tools it
// added and removed. Shown in a release's cause row, its ruled-out row and
// its chip's popover.

// The tools a release removed and added, as its marker named them: a chip
// each, "− docs_lookup" on the danger tint and "+ code_search" on the
// success tint, as the prompt diff marks its lines.
const TOOL_CHIP = {
  removed: {
    mark: "−",
    word: "Removed",
    sx: { bgcolor: "status.danger.bg", color: "status.danger.fg" },
  },
  added: {
    mark: "+",
    word: "Added",
    sx: { bgcolor: "status.success.bg", color: "status.success.fg" },
  },
};

export function ReleaseTools({ tools }) {
  const removed = tools?.removed ?? [];
  const added = tools?.added ?? [];
  if (!removed.length && !added.length) return null;
  const chips = [
    ...removed.map((name) => ({ side: "removed", name })),
    ...added.map((name) => ({ side: "added", name })),
  ];
  return (
    <Box data-testid="why-release-tools">
      <Typography
        variant="s3"
        component="p"
        sx={{ color: "text.tertiary", mb: 0.5 }}
      >
        Tools
      </Typography>
      <Stack
        role="list"
        aria-label="Tools changed"
        direction="row"
        flexWrap="wrap"
        gap={0.75}
      >
        {chips.map(({ side, name }) => (
          <Chip
            key={`${side}:${name}`}
            role="listitem"
            size="small"
            label={`${TOOL_CHIP[side].mark} ${name}`}
            aria-label={`${TOOL_CHIP[side].word} ${name}`}
            data-side={side}
            sx={TOOL_CHIP[side].sx}
          />
        ))}
      </Stack>
    </Box>
  );
}

ReleaseTools.propTypes = {
  tools: PropTypes.shape({
    added: PropTypes.arrayOf(PropTypes.string),
    removed: PropTypes.arrayOf(PropTypes.string),
  }),
};

// A release's notes as text. Only an http(s) address links, and it opens
// apart from the page.
export function ReleaseNotes({ notes }) {
  if (!notes?.length) return null;
  return (
    <Box data-testid="why-release-notes">
      <Typography
        variant="s3"
        component="p"
        sx={{ color: "text.tertiary", mb: 0.5 }}
      >
        Release notes
      </Typography>
      {/* Bulleted, as the design lists a release's notes. */}
      <Stack
        component="ul"
        gap={0.25}
        sx={{ m: 0, pl: 2, listStyle: "disc", color: "text.secondary" }}
      >
        {notes.map((note) => (
          <Stack
            key={note.key}
            component="li"
            direction="row"
            alignItems="baseline"
            gap={1}
            data-testid="why-release-note"
            sx={{ minWidth: 0, display: "list-item" }}
          >
            {note.name && (
              <Typography
                variant="s3"
                component="span"
                sx={{ color: "text.tertiary", flexShrink: 0, mr: 1 }}
              >
                {note.name}
              </Typography>
            )}
            {note.href ? (
              <Link
                href={note.href}
                target="_blank"
                rel="noopener noreferrer"
                variant="s1"
                underline="hover"
                sx={{ overflowWrap: "anywhere", minWidth: 0 }}
              >
                {note.text}
              </Link>
            ) : (
              <Typography
                variant="s1"
                component="span"
                sx={{ overflowWrap: "anywhere", minWidth: 0 }}
              >
                {note.text}
              </Typography>
            )}
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}

ReleaseNotes.propTypes = {
  notes: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      name: PropTypes.string.isRequired,
      text: PropTypes.string.isRequired,
      href: PropTypes.string,
    }),
  ).isRequired,
};
