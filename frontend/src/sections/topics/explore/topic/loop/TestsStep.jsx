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
  capital,
  counted,
  environmentNews,
  environmentSituation,
  expectedCases,
  hollow,
  sharedMost,
  takesCases,
  testTotals,
  testsState,
} from "./loopModel";
import { ChoiceList, LoopStep, useTile } from "./LoopParts";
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
 * The choice the drawer opens on: the one an address asked for, else the
 * environment where something waits for the person, else what is there
 * already, else the environment where one takes sessions or has news (being
 * built, waiting for an answer, stopped), else the dataset, which needs
 * nothing. Where environments can't be run, only what the topic sent there
 * leads to them.
 */
function firstChoice({
  asked,
  dataset,
  tests,
  shared,
  environments,
  runnerReady,
}) {
  if (asked) return asked;
  const { inside, archived, to_review, to_save, waiting } = testTotals(tests);
  if (to_review + to_save + waiting > 0) return CHOICES.environment;
  if (dataset) return CHOICES.dataset;
  if (inside + archived > 0) return CHOICES.environment;
  if (!runnerReady) return CHOICES.dataset;
  if (sharedMost(shared).sessions > 0) return CHOICES.environment;
  const list = environments ?? [];
  const news = environmentNews(environmentSituation({ environments: list }));
  return news || list.some(takesCases) ? CHOICES.environment : CHOICES.dataset;
}

const SITUATION_NOTES = {
  unavailable: "Not available here",
  building: "Being built",
  waiting: "Waits for you",
  stopped: "Build stopped",
};

const DATASET_STATES = { filling: "Being filled", empty: "Empty" };

/** What the environment choice costs, or how far it got, at its right. */
function environmentNote({ tests, shared }, state) {
  const {
    added,
    drafting,
    waiting,
    to_review: review,
    to_save: unsaved,
    archived,
  } = testTotals(tests);
  if (added > 0)
    return {
      made: true,
      state: counted(added, { one: "test", many: "tests" }),
    };
  if (review > 0) return { state: `${formatCount(review)} to review` };
  if (unsaved > 0) return { state: `${formatCount(unsaved)} to save` };
  if (drafting > 0) return { state: "Being drafted" };
  if (waiting > 0) return { state: "Not drafted yet" };
  if (archived > 0) return { state: `${formatCount(archived)} archived` };
  const { sessions } = sharedMost(shared);
  if (sessions > 0) return { state: `${formatCount(sessions)} there already` };
  return { state: SITUATION_NOTES[state.situation?.kind] ?? "Uses credits" };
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
  runnerReady,
  simulation,
  filterText,
  onOpen,
  onClose,
}) {
  const { dataset = null, tests = [], shared = [] } = loop.data ?? {};
  const [choice, setChoice] = useState(() =>
    firstChoice({
      asked,
      dataset,
      tests,
      shared,
      environments: environments.data,
      runnerReady,
    }),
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
    // As many more as an environment has, to find those it has not.
    beyond:
      Math.max(0, ...tests.map((one) => one.sent)) +
      sharedMost(shared).sessions +
      sharedMost(shared).archived,
    enabled: true,
  });
  const common = {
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
  const datasetProps = useDatasetChoice({
    ...common,
    loop,
    made: dataset,
    onOpen,
  });
  const { dialogs, ...environmentProps } = useEnvironmentChoice({
    ...common,
    tests,
    shared,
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
                made: Boolean(dataset) && !hollow(dataset),
                state: dataset
                  ? DATASET_STATES[hollow(dataset)] ?? "Built"
                  : "Free",
              },
              {
                value: CHOICES.environment,
                title: "Environment",
                text: "The cases as tests your agent is run against.",
                ...environmentNote({ tests, shared }, state),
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
  runnerReady: PropTypes.bool.isRequired,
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
  runnerReady = true,
  simulation = null,
  filterText = "",
  open,
  onOpen,
  onClose,
  flash = false,
}) {
  const [tile, fromTile] = useTile();
  const made = loop.data;
  const situation =
    environments.data && runnerReady
      ? environmentSituation({ environments: environments.data })
      : null;
  const { done, text } = testsState({
    dataset: made?.dataset,
    tests: made?.tests,
    shared: made?.shared,
    situation,
  });
  // Nothing was started where all there is to say is that one is ready.
  const begun = text && text !== capital(environmentNews({ kind: "ready" }));
  let meta = text ?? "Dataset or environment";
  let tip = `Up to ${formatCount(FAILING_CAP)} ${units.many} that went wrong and ${formatCount(PASSING_CAP)} that went right as a dataset, or those that went wrong as tests in an environment. ${counted(expectedCases(topic, lens), CASES)} now.`;
  let onClick = onOpen;
  if (loop.isLoading) meta = "Checking…";
  else if (loop.isError) {
    meta = "Couldn't check";
    tip = "Click to check again.";
    onClick = () => loop.refetch();
  } else if (done) tip = "Done. Click to view it, or to build the other one.";
  else if (begun) tip = "Click to go on with it.";

  return (
    <>
      <LoopStep
        ref={tile}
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
          runnerReady={runnerReady}
          simulation={simulation}
          filterText={filterText}
          onOpen={fromTile(onOpen)}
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
  // Whether this installation runs environments.
  runnerReady: PropTypes.bool,
  // Simulate's newest run with a winning fix for this topic, or null.
  simulation: PropTypes.shape({
    with_fix: PropTypes.number,
    was: PropTypes.number,
    cases: PropTypes.number,
    environment_id: PropTypes.string,
    fix_run_id: PropTypes.string,
  }),
  // What the page is narrowed to, in words; "" for the whole topic.
  filterText: PropTypes.string,
  open: PropTypes.bool.isRequired,
  onOpen: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  flash: PropTypes.bool,
};
