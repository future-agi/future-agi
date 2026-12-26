import React, { useState } from "react";
import PropTypes from "prop-types";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import ConfirmStepDrawer from "../ConfirmStepDrawer";
import { useTopicCases } from "./loopApi";
import {
  CASES,
  CHOICES,
  FAILING_CAP,
  PASSING_CAP,
  counted,
  environmentSituation,
  expectedCases,
  takesCases,
  testTotals,
  testsState,
} from "./loopModel";
import { ChoiceList, LoopStep } from "./LoopParts";
import { useDatasetChoice } from "./useDatasetChoice";
import {
  useEnvironmentChoice,
  useEnvironmentSituation,
} from "./useEnvironmentChoice";

// Step 2, Build tests: the topic's cases become a dataset, rows to
// experiment on, or tests in an environment, which your agent is run against.
// The two are equals: one can be made after the other, and the step is done
// once either is there. The tile says which, and what waits for a person.

/**
 * The choice the drawer opens on: the one an address asked for, else what is
 * there already, else the environment where one takes sessions, else the
 * dataset, which needs nothing.
 */
function firstChoice({ asked, dataset, tests, environments }) {
  if (asked) return asked;
  const { inside } = testTotals(tests);
  if (dataset) return CHOICES.dataset;
  if (inside > 0 || (environments ?? []).some(takesCases))
    return CHOICES.environment;
  return CHOICES.dataset;
}

/** What the environment choice costs, or how far it got, at its right. */
function environmentNote(tests, state) {
  const { inside, added, to_review: review } = testTotals(tests);
  if (added > 0)
    return {
      made: true,
      state: counted(added, { one: "test", many: "tests" }),
    };
  if (review > 0) return { state: `${formatCount(review)} to review` };
  if (inside > 0) return { state: "Being drafted" };
  if (state.situation?.kind === "unavailable")
    return { state: "Not available here" };
  if (state.situation?.kind === "building") return { state: "Being built" };
  return { state: "Uses credits" };
}

function TestsDrawer({
  asked,
  projectId,
  topic,
  lens,
  window,
  unit,
  units,
  loop,
  environments,
  simulation,
  filterText,
  onOpen,
  onClose,
}) {
  const { dataset = null, tests = [] } = loop.data ?? {};
  const [choice, setChoice] = useState(() =>
    firstChoice({ asked, dataset, tests, environments: environments.data }),
  );
  const state = useEnvironmentSituation({
    projectId,
    environments,
    enabled: true,
  });
  const cases = useTopicCases({
    projectId,
    topic,
    lens,
    window,
    enabled: true,
  });
  const shared = {
    projectId,
    topic,
    lens,
    window,
    unit,
    units,
    filterText,
    cases,
    onClose,
  };
  const datasetProps = useDatasetChoice({ ...shared, made: dataset, onOpen });
  const { dialogs, ...environmentProps } = useEnvironmentChoice({
    ...shared,
    tests,
    state,
    simulation,
  });
  const shown = choice === CHOICES.dataset ? datasetProps : environmentProps;

  return (
    <>
      <ConfirmStepDrawer
        open
        onClose={onClose}
        title="Build tests"
        subtitle={topic.name}
        projectId={projectId}
        lead={
          <ChoiceList
            label="Build tests as"
            value={choice}
            onChange={setChoice}
            disabled={Boolean(shown.busy)}
            options={[
              {
                value: CHOICES.dataset,
                title: "Dataset",
                text: "The cases as rows, for experiments and prompts.",
                made: Boolean(dataset),
                state: dataset ? "Built" : "Free",
              },
              {
                value: CHOICES.environment,
                title: "Environment",
                text: "The cases as tests your agent is run against.",
                ...environmentNote(tests, state),
              },
            ]}
          />
        }
        {...shown}
      />
      {dialogs}
    </>
  );
}

TestsDrawer.propTypes = {
  asked: PropTypes.string,
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  lens: PropTypes.string.isRequired,
  window: PropTypes.object.isRequired,
  unit: PropTypes.string.isRequired,
  units: PropTypes.object.isRequired,
  loop: PropTypes.object.isRequired,
  environments: PropTypes.object.isRequired,
  simulation: PropTypes.object,
  filterText: PropTypes.string,
  onOpen: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

export default function TestsStep({
  n,
  asked = null,
  projectId,
  topic,
  lens,
  window,
  unit = "sessions",
  units,
  loop,
  environments,
  simulation = null,
  filterText = "",
  open,
  onOpen,
  onClose,
  flash = false,
}) {
  const made = loop.data;
  const { done, text } = testsState({
    dataset: made?.dataset,
    tests: made?.tests,
    situation: environments.data
      ? environmentSituation({ environments: environments.data })
      : null,
  });
  let meta = text ?? "Dataset or environment";
  let tip = `Up to ${formatCount(FAILING_CAP)} ${units.many} that went wrong and ${formatCount(PASSING_CAP)} that went right as a dataset, or those that went wrong as tests in an environment. ${counted(expectedCases(topic, lens), CASES)} now.`;
  let onClick = onOpen;
  if (loop.isLoading) meta = "Checking…";
  else if (loop.isError) {
    meta = "Couldn't check";
    tip = "Click to check again.";
    onClick = () => loop.refetch();
  } else if (done) tip = "Done. Click to view it, or to build the other one.";
  else if (text) tip = "Click to go on with it.";

  return (
    <>
      <LoopStep
        n={n}
        title="Build tests"
        meta={meta}
        done={done}
        doneText={text ?? undefined}
        tip={tip}
        onClick={onClick}
        unavailable={loop.isLoading}
        flash={flash}
      />
      {open && loop.isSuccess && (
        <TestsDrawer
          key={asked}
          asked={asked}
          projectId={projectId}
          topic={topic}
          lens={lens}
          window={window}
          unit={unit}
          units={units}
          loop={loop}
          environments={environments}
          simulation={simulation}
          filterText={filterText}
          onOpen={onOpen}
          onClose={onClose}
        />
      )}
    </>
  );
}

TestsStep.propTypes = {
  n: PropTypes.number,
  // The choice an address asked for (`CHOICES`), or null.
  asked: PropTypes.string,
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  lens: PropTypes.string.isRequired,
  window: PropTypes.object.isRequired,
  unit: PropTypes.string,
  units: PropTypes.object.isRequired,
  // What the loop made for the topic (useTopicLoop).
  loop: PropTypes.object.isRequired,
  // The project's environments (useLinkedEnvironments).
  environments: PropTypes.object.isRequired,
  // Simulate's newest run with a winning fix for this topic, or null.
  simulation: PropTypes.shape({
    with_fix: PropTypes.number,
    was: PropTypes.number,
    cases: PropTypes.number,
  }),
  // What the page is narrowed to, in words; "" for the whole topic.
  filterText: PropTypes.string,
  open: PropTypes.bool.isRequired,
  onOpen: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  flash: PropTypes.bool,
};
