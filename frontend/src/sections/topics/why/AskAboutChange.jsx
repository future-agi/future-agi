import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  Chip,
  InputAdornment,
  Stack,
  TextField,
  Tooltip,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  askLink,
  insightsReportLink,
} from "src/sections/projects/observeHandoff";
import { fetchTopicUnits } from "src/sections/topics/explore/api/topicApi";
import { useTopicsConfig } from "src/sections/topics/explore/api/configApi";
import {
  askQuestions,
  askSeed,
  explainedTopic,
  reportQuestion,
  reportSeed,
} from "./whyApi";
import { behaviourQuestion, storyQuestions } from "./whyBehaviour";

// The last row of the page: one input to ask about this change, and a
// quiet Report button. A typed question (Enter) or one of up to three
// suggestions shown while the row has focus opens the hub's Ask with the
// explanation's scope, its windows and its split by version; Enter with
// nothing typed asks the first suggestion, as the design does. Report
// opens a new report in the hub's Reports on the traffic after the change.
// The links are built on click: building one keeps its seed in session
// storage.
//
// A live topic's explanation hands its topic over: Ask reads every unit
// Topics put in it over the explanation's days, and a report reads the
// topic's units over the days it compares, before and after the change (the
// newest REPORT_UNITS), as the topic page's own Report does. Topics'
// settings say whether those units are sessions or traces.

// The most units a report from a topic reads, as the topic page sends.
const REPORT_UNITS = 1000;

function AskRow({ explanation, projectId, unit = "sessions" }) {
  const navigate = useNavigate();
  const [text, setText] = useState("");
  const [focused, setFocused] = useState(false);
  const [busy, setBusy] = useState(false);
  const topic = explainedTopic(explanation);
  const options = topic ? { unit } : {};
  // The story's own question first, from what the runs did differently.
  const questions = storyQuestions(
    askQuestions(explanation),
    behaviourQuestion(explanation),
  );
  const scope = reportSeed(explanation, options).label;
  // A report still collecting the topic's units when the page goes stops.
  const active = useRef(null);
  useEffect(() => () => active.current?.abort(), []);

  const ask = (question) => {
    const asked = question.trim() || questions[0]?.question || "";
    if (!asked || !projectId) return;
    const seed = askSeed(explanation, asked, options);
    navigate(askLink(projectId, seed, { target: "hub" }));
  };

  const topicReport = async (seed) => {
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    try {
      // A report reads as many units from the days before the change as
      // from the days after it, so neither side is crowded out by the
      // other's newest, and its units span the same days Ask reads. A split
      // by version reads both too: the server puts each unit in its group
      // by what it ran, and the earlier versions ran mostly before.
      const before = seed.windows?.before;
      const after = seed.windows?.after;
      const windows = before && after ? [after, before] : [seed.window ?? []];
      const limit = Math.floor(REPORT_UNITS / windows.length);
      const reads = await Promise.all(
        windows.map(([start, end]) =>
          fetchTopicUnits(
            projectId,
            topic.topicId,
            { start, end, limit },
            controller.signal,
          ),
        ),
      );
      if (controller.signal.aborted) return;
      const selected = reads[0];
      const ids = [
        ...new Set(
          reads.flatMap((read) =>
            Array.isArray(read?.unit_ids) ? read.unit_ids : [],
          ),
        ),
      ];
      if (!ids.length) {
        enqueueSnackbar(`No retained ${unit} in this topic to report on.`, {
          variant: "info",
        });
        return;
      }
      // The question names the units the report reads.
      const readUnit = selected?.unit === "traces" ? "traces" : seed.unit;
      navigate(
        insightsReportLink(
          projectId,
          {
            ...seed,
            unit: readUnit,
            question:
              readUnit === seed.unit
                ? seed.question
                : reportQuestion(explanation, readUnit),
            population: ids.map((id) => ({ id, time: "", user_id: "" })),
          },
          { target: "hub" },
        ),
      );
    } catch {
      if (!controller.signal.aborted) {
        enqueueSnackbar(`Could not collect this topic's ${unit}.`, {
          variant: "error",
        });
      }
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  };

  const report = () => {
    if (!projectId || busy) return;
    const seed = reportSeed(explanation, options);
    if (topic) {
      topicReport(seed);
      return;
    }
    navigate(insightsReportLink(projectId, seed, { target: "hub" }));
  };

  return (
    <Box
      component="section"
      aria-label="Ask about this change"
      data-testid="why-ask"
      // The suggestions stay while the focus is anywhere in the row, so the
      // keyboard can move from the input to them.
      onFocus={() => setFocused(true)}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) {
          setFocused(false);
        }
      }}
      sx={{ mt: 3 }}
    >
      <Stack direction="row" alignItems="center" gap={1}>
        {/* The design's 40px input in the system's sizes: its larger field
            (36px), and the button beside it at the same height. */}
        <TextField
          fullWidth
          size="medium"
          placeholder="Ask about this change"
          value={text}
          onChange={(event) => setText(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.nativeEvent?.isComposing) {
              event.preventDefault();
              ask(text);
            }
          }}
          inputProps={{ "aria-label": "Ask about this change" }}
          InputProps={{
            startAdornment: (
              <InputAdornment position="start">
                <Iconify
                  icon="solar:magic-stick-3-linear"
                  width={14}
                  sx={{ color: "primary.main" }}
                />
              </InputAdornment>
            ),
          }}
        />
        <Tooltip
          title={scope ? `New report on ${scope}` : "New report"}
          describeChild
          arrow
        >
          <Button
            variant="outlined"
            color="inherit"
            size="large"
            onClick={report}
            disabled={busy}
            sx={{ flexShrink: 0 }}
          >
            Report
          </Button>
        </Tooltip>
      </Stack>
      {focused && questions.length > 0 && (
        <Stack
          direction="row"
          flexWrap="wrap"
          gap={1}
          sx={{ mt: 1 }}
          data-testid="why-ask-suggestions"
        >
          {questions.map((item) => (
            <Chip
              key={item.key}
              size="small"
              variant="outlined"
              label={item.label ?? item.question}
              // The whole question, for a chip cut short by its width or
              // named short.
              title={item.question}
              // Keeps the focus in the input, so the click lands.
              onMouseDown={(event) => event.preventDefault()}
              onClick={() => ask(item.question)}
              sx={{ maxWidth: 280 }}
            />
          ))}
        </Stack>
      )}
    </Box>
  );
}

AskRow.propTypes = {
  explanation: PropTypes.object,
  projectId: PropTypes.string,
  /** A topic's units, as Topics' settings name them. */
  unit: PropTypes.oneOf(["sessions", "traces"]),
};

// A live topic's row: its units are read from Topics' settings.
function TopicAskRow({ explanation, projectId }) {
  const config = useTopicsConfig(projectId);
  const unit = config.data?.unit === "traces" ? "traces" : "sessions";
  return <AskRow explanation={explanation} projectId={projectId} unit={unit} />;
}

TopicAskRow.propTypes = {
  explanation: PropTypes.object,
  projectId: PropTypes.string,
};

export default function AskAboutChange({ explanation, projectId }) {
  if (explainedTopic(explanation)) {
    return <TopicAskRow explanation={explanation} projectId={projectId} />;
  }
  return <AskRow explanation={explanation} projectId={projectId} />;
}

AskAboutChange.propTypes = {
  /** The explanation: `{ request, result }`. */
  explanation: PropTypes.object,
  /** The explanation's own project. */
  projectId: PropTypes.string,
};
