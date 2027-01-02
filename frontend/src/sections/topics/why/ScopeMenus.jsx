import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Tooltip } from "@mui/material";
import CompareMenu, {
  SelectText,
  compareTip,
  compareValue,
} from "./CompareMenu";
import MeasureMenu from "./MeasureMenu";
import TopicMeasureMenu, { topicMeasureValue } from "./TopicMeasureMenu";
import TopicScopeMenu, { topicScopeValue } from "./TopicScopeMenu";
import { topicExplanationRequest } from "./whyApi";
import {
  topicCompareBlock,
  topicScopeText,
  useTopicReadsOn,
} from "./whyTopics";

// A topic's Compare asks the topic again: around the release `markerId`
// names, or with none (null) as the change found in the series.
const topicQuestion = (explanation) => (markerId) =>
  topicExplanationRequest(
    explanation,
    markerId ? { markerId } : { auto: true },
  );

/**
 * A toolbar value that is set by the explanation and cannot be changed
 * here, drawn like the Measure and Compare buttons ("Scope Whole project")
 * but with no menu; its tooltip says what it holds.
 */
export function FixedControl({ label, value, tip, testId }) {
  return (
    // describeChild keeps the control's text as its name.
    <Tooltip title={tip || ""} describeChild>
      <Box
        component="span"
        tabIndex={0}
        data-testid={testId}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          maxWidth: "100%",
          minWidth: 0,
          height: 30,
          px: 1.25,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "4px",
          typography: "s1",
          "&:focus-visible": {
            outline: (theme) => `2px solid ${theme.palette.border.focus}`,
            outlineOffset: 1,
          },
        }}
      >
        <SelectText label={label} value={value} />
      </Box>
    </Tooltip>
  );
}

FixedControl.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  tip: PropTypes.string,
  testId: PropTypes.string,
};

// A topic's Measure, Scope and Compare while Topics does not answer the
// project's reads: what the explanation holds, with no menu, as each pick
// would read its lens from Topics or start a topic's explanation there.
function FixedTopicControls({ explanation, children }) {
  return (
    <>
      <FixedControl
        label="Measure"
        value={topicMeasureValue(explanation)}
        tip="The number this explains"
        testId="why-scope-measure"
      />
      <FixedControl
        label="Scope"
        value={topicScopeValue(explanation)}
        tip={topicScopeText(explanation)}
        testId="why-scope-scope"
      />
      {children}
      <FixedControl
        label="Compare"
        value={compareValue(explanation)}
        tip={compareTip(explanation)}
        testId="why-scope-compare"
      />
    </>
  );
}

FixedTopicControls.propTypes = {
  explanation: PropTypes.object.isRequired,
  children: PropTypes.node,
};

function ShownScopeMenus({ explanation, projectId, onAddMarker, children }) {
  // Measure, Scope and Compare each start a new explanation and open it:
  // while one is answering, all are off, so two starts never race to open.
  const [busy, setBusy] = useState(false);
  const topic = explanation.request?.metric?.type === "topic_measure";
  // Topics' settings are read only for a topic's explanation.
  const topicReads = useTopicReadsOn(topic ? projectId : undefined);
  // Nor does a topic that is no longer in the project take a new question.
  if (topic && (!topicReads || explanation.topic_gone)) {
    return (
      <FixedTopicControls explanation={explanation}>
        {children}
      </FixedTopicControls>
    );
  }
  if (topic) {
    // A topic's own menus keep its topic: its measures, the other topics
    // of its lens, and the same topic around a release.
    return (
      <>
        <TopicMeasureMenu
          explanation={explanation}
          projectId={projectId}
          busy={busy}
          setBusy={setBusy}
        />
        <TopicScopeMenu
          explanation={explanation}
          projectId={projectId}
          busy={busy}
          setBusy={setBusy}
        />
        {children}
        <CompareMenu
          explanation={explanation}
          projectId={projectId}
          onAddMarker={onAddMarker}
          busy={busy}
          setBusy={setBusy}
          buildRequest={topicQuestion(explanation)}
          disabledReason={topicCompareBlock(explanation)}
        />
      </>
    );
  }
  return (
    <>
      <MeasureMenu
        explanation={explanation}
        projectId={projectId}
        busy={busy}
        setBusy={setBusy}
      />
      {children}
      <CompareMenu
        explanation={explanation}
        projectId={projectId}
        onAddMarker={onAddMarker}
        busy={busy}
        setBusy={setBusy}
      />
    </>
  );
}

ShownScopeMenus.propTypes = {
  /** The saved explanation the menus ask about. */
  explanation: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  /** Opens the "Add a release marker" drawer. */
  onAddMarker: PropTypes.func,
  /** Shown before Compare. */
  children: PropTypes.node,
};

// One set of menus per project and explanation on screen. Moving to
// another one mounts a fresh set, so a start still answering for the one
// left neither opens nor reports anything, even if the user comes back to
// it, and never holds the new set off.
export default function ScopeMenus({ explanation, projectId, ...rest }) {
  return (
    <ShownScopeMenus
      key={`${projectId ?? ""}:${explanation?.id ?? ""}`}
      explanation={explanation}
      projectId={projectId}
      {...rest}
    />
  );
}

ScopeMenus.propTypes = ShownScopeMenus.propTypes;
