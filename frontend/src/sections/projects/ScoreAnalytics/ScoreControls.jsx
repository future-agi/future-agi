import React, { useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import {
  Box,
  ButtonBase,
  Link,
  Menu,
  MenuItem,
  Stack,
  TextField,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { dsRadius } from "src/theme/ds-tokens";
import DateRangePill from "../LLMTracing/DateRangePill";
import { FOCUS_SX, ScoreTypeIcon, TEXT_LINK_SX } from "./scoreParts";
import { SOURCE_LABELS } from "./scoreText";

// What stands above the page: whose scores and when, and on one score's page
// the way back and to the other scores.

const DATES_HINT =
  "Dates here are when a score was given, not when its trace ran. The filters of the Trace list do not apply.";

/** Who can be picked: everyone, the people together and by name, and each
 * other giver there is. The one that is picked is always there. */
function choicesOf(givers, source, person) {
  const people = givers.filter((entry) => entry.score_source === "human");
  const others = givers.filter((entry) => entry.score_source !== "human");
  const choices = [{ value: "", label: "Everyone" }];
  if (people.length)
    choices.push({
      value: "human",
      label: SOURCE_LABELS.human,
      n: people.reduce((sum, entry) => sum + entry.n, 0),
    });
  people
    .filter((entry) => entry.annotator_id)
    .forEach((entry) =>
      choices.push({
        value: `human:${entry.annotator_id}`,
        label: entry.name || "Someone no longer here",
        n: entry.n,
        isPerson: true,
      }),
    );
  others.forEach((entry) =>
    choices.push({
      value: entry.score_source,
      label: SOURCE_LABELS[entry.score_source] ?? entry.score_source,
      n: entry.n,
    }),
  );
  const picked = person ? `human:${person}` : source;
  if (!choices.some((choice) => choice.value === picked))
    choices.push({
      value: picked,
      label: person ? "One person" : SOURCE_LABELS[source] ?? source,
      isPerson: Boolean(person),
    });
  return { choices, picked };
}

export default function ScoreControls({
  givers,
  source,
  person,
  onGiver,
  dateFilter,
  dateOption,
  setDate,
}) {
  const { choices, picked } = choicesOf(givers, source, person);
  const pickedLabel = choices.find((choice) => choice.value === picked).label;
  return (
    <Stack direction="row" gap={1} alignItems="center" flexWrap="wrap">
      <TextField
        select
        size="small"
        value={picked}
        onChange={(event) => {
          const [nextSource, nextPerson = ""] = event.target.value.split(":");
          onGiver(nextSource, nextPerson);
        }}
        sx={{ minWidth: 150 }}
        SelectProps={{
          displayEmpty: true,
          SelectDisplayProps: { "aria-label": `Given by: ${pickedLabel}` },
          renderValue: () => (
            <>
              <Box component="span" sx={{ color: "text.tertiary" }}>
                Given by
              </Box>{" "}
              {pickedLabel}
            </>
          ),
        }}
      >
        {choices.map((choice) => (
          <MenuItem
            key={choice.value}
            value={choice.value}
            sx={{
              display: "flex",
              justifyContent: "space-between",
              gap: 3,
              ...(choice.isPerson && { pl: 3 }),
            }}
          >
            {choice.label}
            {choice.n != null && (
              <Box
                component="span"
                sx={{
                  color: "text.tertiary",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {choice.n.toLocaleString()}
              </Box>
            )}
          </MenuItem>
        ))}
      </TextField>
      <DateRangePill
        dateFilter={{ dateFilter, dateOption }}
        setDateFilter={setDate}
        sx={{ height: 28 }}
      />
      <CustomTooltip show title={DATES_HINT} enterTouchDelay={0}>
        <Box
          component="span"
          tabIndex={0}
          role="img"
          aria-label={DATES_HINT}
          sx={{ display: "inline-flex", color: "text.tertiary", ...FOCUS_SX }}
        >
          <Iconify icon="solar:info-circle-linear" width={14} />
        </Box>
      </CustomTooltip>
    </Stack>
  );
}
ScoreControls.propTypes = {
  givers: PropTypes.array.isRequired,
  source: PropTypes.string,
  person: PropTypes.string,
  onGiver: PropTypes.func.isRequired,
  dateFilter: PropTypes.array,
  dateOption: PropTypes.string,
  setDate: PropTypes.func.isRequired,
};

/** "Annotation scores / Helpful", where the name is a menu of the others. */
export function ScoreCrumb({ name, scoreId, labels, scoreHref }) {
  const [anchor, setAnchor] = useState(null);
  const canSwitch = labels.length > 1;
  return (
    <Stack
      component="nav"
      aria-label="Annotation scores"
      direction="row"
      gap={0.75}
      alignItems="center"
      sx={{ fontSize: 13, lineHeight: "20px", minWidth: 0 }}
    >
      <Link
        component={RouterLink}
        to={scoreHref("")}
        sx={{
          ...TEXT_LINK_SX,
          color: "text.secondary",
          whiteSpace: "nowrap",
          textDecoration: "none",
          "&:hover": { textDecoration: "underline" },
        }}
      >
        Annotation scores
      </Link>
      <Box component="span" aria-hidden sx={{ color: "text.disabled" }}>
        /
      </Box>
      <ButtonBase
        aria-label={`${name || "This score"}, show another score`}
        aria-haspopup="menu"
        aria-expanded={anchor ? "true" : undefined}
        disabled={!canSwitch}
        onClick={(event) => setAnchor(event.currentTarget)}
        sx={{
          font: "inherit",
          fontWeight: 600,
          minWidth: 0,
          gap: 0.5,
          px: 0.5,
          ml: -0.5,
          borderRadius: `${dsRadius.sm}px`,
          "&:hover": { bgcolor: "action.hover" },
          ...FOCUS_SX,
        }}
      >
        <Box
          component="span"
          aria-current="page"
          sx={{
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {name || "…"}
        </Box>
        {canSwitch && <Iconify icon="solar:alt-arrow-down-linear" width={13} />}
      </ButtonBase>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        slotProps={{ paper: { sx: { maxHeight: 360, maxWidth: 320 } } }}
      >
        {labels.map((label) => (
          <MenuItem
            key={label.id}
            component={RouterLink}
            to={scoreHref(label.id)}
            selected={label.id === scoreId}
            onClick={() => setAnchor(null)}
            sx={{ gap: 1 }}
          >
            <ScoreTypeIcon type={label.type} />
            <Box
              component="span"
              sx={{ overflow: "hidden", textOverflow: "ellipsis" }}
            >
              {label.name}
            </Box>
          </MenuItem>
        ))}
      </Menu>
    </Stack>
  );
}
ScoreCrumb.propTypes = {
  name: PropTypes.string,
  scoreId: PropTypes.string,
  labels: PropTypes.array.isRequired,
  scoreHref: PropTypes.func.isRequired,
};
