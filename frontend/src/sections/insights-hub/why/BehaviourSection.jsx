import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import { Box, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import BehaviourRows from "./BehaviourRows";
import ExamplePair from "./ExamplePair";
import FlipBar from "./FlipBar";
import PathDiff from "./PathDiff";
import {
  behaviourOf,
  examplePairOf,
  flipWords,
  flipsOf,
  foldPath,
  sectionOf,
  showsPairs,
} from "./whyBehaviour";

// What the agent does differently with the change: the behaviour rows and
// the top path diff, then, for a cause or a new eval, the flip bar and one
// example pair when the snapshot saved them. The title follows the kind of
// change; a new mix of requests starts folded to its title row. Nothing is
// drawn for normal ups and downs, for a verdict with no kind of change, or
// when the snapshot holds none of these parts.

export default function BehaviourSection({ result, worse = null }) {
  const section = sectionOf(result);
  const [open, setOpen] = useState(!section?.folded);
  const titleId = useId();
  const bodyId = useId();
  if (!section) return null;
  const model = behaviourOf(result);
  const pairs = showsPairs(result);
  const flips = pairs ? flipsOf(result) : null;
  const example = pairs ? examplePairOf(result) : null;
  if (!model && !flips && !example) return null;
  const measurement = result?.family === "measurement";

  const toggle = section.folded ? (
    <IconButton
      size="small"
      aria-expanded={open}
      aria-controls={open ? bodyId : undefined}
      aria-label={open ? `Hide ${section.title}` : `Show ${section.title}`}
      onClick={() => setOpen((value) => !value)}
      sx={{ color: "text.tertiary" }}
    >
      <Iconify
        icon="solar:alt-arrow-down-linear"
        width={14}
        sx={{ transform: open ? "rotate(180deg)" : "none" }}
      />
    </IconButton>
  ) : null;

  return (
    <Section
      component="section"
      aria-labelledby={titleId}
      data-testid="why-behaviour"
      title={
        <Box component="span" id={titleId} role="heading" aria-level={3}>
          {section.title}
        </Box>
      }
      actions={toggle}
      sx={{ mt: 3 }}
    >
      {open && (
        <Stack id={bodyId} gap={2}>
          {model && (
            <Stack gap={2} data-testid="why-behaviour-block">
              {model.rows.length > 0 && (
                <BehaviourRows
                  rows={model.rows}
                  sides={model.sides}
                  worse={worse}
                  groups={model.groups}
                />
              )}
              {model.path && (
                <PathDiff
                  path={model.path}
                  sides={model.sides}
                  folded={foldPath(model, flipWords(flips, measurement))}
                />
              )}
              {model.reason && (
                <Typography
                  variant="s1"
                  data-testid="why-behaviour-reason"
                  sx={{ color: "text.tertiary" }}
                >
                  {model.reason}
                </Typography>
              )}
            </Stack>
          )}
          {flips && <FlipBar flips={flips} measurement={measurement} />}
          {example && <ExamplePair pair={example} />}
        </Stack>
      )}
    </Section>
  );
}

BehaviourSection.propTypes = {
  /** The explanation's snapshot (`result`). */
  result: PropTypes.object,
  /** true for a change for the worse, false for the better, null if neither. */
  worse: PropTypes.bool,
};
