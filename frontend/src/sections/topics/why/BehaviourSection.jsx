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
  rescoreFlipsOf,
  sectionOf,
  showsPairs,
} from "./whyBehaviour";

// What the agent does differently with the change: the behaviour rows and
// the top path diff, then, for a cause or a new eval, the flip bar and one
// example pair when the snapshot saved them. The title follows the kind of
// change; a new mix of requests starts folded to its title row. Nothing is
// drawn for normal ups and downs, for a verdict with no kind of change, or
// when the snapshot holds none of these parts.

const ACROSS_EVERY_TOPIC = "Across every topic's runs, with and without it";
// The rows (or, with none shown, the paths) read every topic's runs; the
// pairs, this topic's own sessions.
const pairsInTopic = (what) =>
  `${what} across every topic's runs; pairs from this topic`;

// The section's caption: what its rows and its pairs were read over, when
// that is not the whole of what the page explains. It names what the
// section shows: rows left out for saying nothing are not named.
function acrossText(behaviour, model) {
  if (behaviour?.across !== "project") return null;
  if (behaviour?.pairs_across !== "topic") return ACROSS_EVERY_TOPIC;
  if (model?.rows?.length) return pairsInTopic("Rows");
  return model?.path
    ? pairsInTopic("Paths")
    : "Across every topic's runs; pairs from this topic";
}

export default function BehaviourSection({
  result,
  explanation = null,
  worse = null,
  projectId = null,
}) {
  const section = sectionOf(result);
  const [open, setOpen] = useState(!section?.folded);
  const titleId = useId();
  const bodyId = useId();
  if (!section) return null;
  const model = behaviourOf(result);
  const pairs = showsPairs(result);
  // When the eval changed, its re-score's flips: the same runs scored twice.
  const flips = pairs ? flipsOf(result) : rescoreFlipsOf(result, explanation);
  const example = pairs ? examplePairOf(result) : null;
  if (!model && !flips && !example) return null;
  const measurement = result?.family === "measurement";
  // The last step of the runs with the change is marked only when the change
  // made the number worse and some matched pairs went worse, and only for
  // runs that are before and after (not two groups of requests, nor the same
  // runs scored by a new eval).
  const failing =
    worse === true && (flips?.worse ?? 0) > 0 && !model?.groups && !measurement;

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
        width={13}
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
      // A topic's change is read over every topic's runs, which keep the
      // version they ran but not their topic: the section says so.
      description={acrossText(result?.behaviour, model)}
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
                  failing={failing}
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
          {example && (
            <ExamplePair
              pair={example}
              projectId={projectId}
              eventId={
                typeof result?.behaviour?.event_id === "string"
                  ? result.behaviour.event_id
                  : null
              }
              measurement={measurement}
              explanation={explanation}
              worseRuns={flips?.worse ?? 0}
            />
          )}
        </Stack>
      )}
    </Section>
  );
}

BehaviourSection.propTypes = {
  /** The explanation's snapshot (`result`). */
  result: PropTypes.object,
  /** The whole explanation, for the scope and windows "See all" asks about. */
  explanation: PropTypes.object,
  /** true for a change for the worse, false for the better, null if neither. */
  worse: PropTypes.bool,
  /** The explanation's project, for the example pair's traces. */
  projectId: PropTypes.string,
};
