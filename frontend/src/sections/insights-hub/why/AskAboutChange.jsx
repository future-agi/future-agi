import React, { useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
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
  HUB_TARGET,
  askLink,
  insightsReportLink,
} from "src/sections/projects/observeHandoff";
import { askQuestions, askSeed, reportSeed } from "./whyApi";

// The last row of the page: one input to ask about this change, and a
// quiet Report button. A typed question (Enter) or one of up to three
// suggestions shown while the row has focus opens the hub's Ask with the
// explanation's scope, its windows and its split by version; Enter with
// nothing typed does nothing. Report opens a new report in the hub's
// Reports on the traffic after the change. The links are built on click:
// building one keeps its seed in session storage.

export default function AskAboutChange({ explanation, projectId }) {
  const navigate = useNavigate();
  const [text, setText] = useState("");
  const [focused, setFocused] = useState(false);
  const questions = askQuestions(explanation);
  const scope = reportSeed(explanation).label;

  const ask = (question) => {
    const asked = question.trim();
    if (!asked || !projectId) return;
    const seed = askSeed(explanation, asked);
    navigate(askLink(projectId, seed, { target: HUB_TARGET }));
  };
  const report = () => {
    if (!projectId) return;
    const seed = reportSeed(explanation);
    navigate(insightsReportLink(projectId, seed, { target: HUB_TARGET }));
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
        <TextField
          fullWidth
          size="small"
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
                  width={16}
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
            size="small"
            onClick={report}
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
              label={item.question}
              // The whole question, for a chip cut short by its width.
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

AskAboutChange.propTypes = {
  /** The explanation: `{ request, result }`. */
  explanation: PropTypes.object,
  /** The explanation's own project. */
  projectId: PropTypes.string,
};
