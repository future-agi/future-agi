import PropTypes from "prop-types";
import { ACTORS_COPY } from "./actors.constants";
import { ACTOR_FORM_SHAPE, OPTIONS_SHAPE } from "./actors.shapes";
import { KEPT, TRIGGER_INPUTS, whereProblem, words } from "./actorUtils";
import {
  FieldToken,
  Hint,
  Problems,
  Sentence,
  Step,
  Words,
} from "./ActorSentence";

const F = ACTORS_COPY.worldActors.form;

// Comes in: one of the trigger kinds the chosen way of joining runs, then, in the same sentence, the inputs that kind
// takes (`triggerKeys`). Waits and the fallback are in ActorFallbackFields.
export default function ActorTriggerFields({
  form,
  actor,
  triggerOptions,
  triggerKeys,
  actionIds,
  collections,
}) {
  const { initial } = form;
  const takes = (key) => triggerKeys.includes(key);
  // A stored kind the chosen way of joining no longer offers reads by its own name.
  const startModeLabel =
    initial.mode === KEPT
      ? actor.when_label
      : triggerOptions.find((one) => one.value === initial.mode)?.label ||
        words(initial.mode);
  const where = takes("where") ? whereProblem(form.value("triggerWhere")) : "";
  // Ways this environment can't use, each with why: there is nothing for them to name.
  const missing = {
    ...(actionIds.length ? {} : { on_tool: F.kindNoActions }),
    ...(collections.length ? {} : { conditional: F.kindNoCollections }),
  };
  const token = (name, label, extra = {}) => (
    <FieldToken form={form} name={name} label={label} {...extra} />
  );
  return (
    <Step n={1} label={F.trigger}>
      <Sentence>
        {token("mode", F.trigger, {
          options: triggerOptions.map((one) =>
            missing[one.value]
              ? { ...one, disabled: true, note: missing[one.value] }
              : one,
          ),
          startLabel: startModeLabel,
          sentenceCase: false,
          note: F.triggerHelp,
          width: 320,
        })}
        {takes("tool") && (
          <>
            <Words>: </Words>
            {token("triggerTool", F.triggerTool, {
              options: actionIds.map((id) => ({ value: id, label: id })),
              startLabel: initial.triggerTool,
              emptyLabel: F.triggerToolEmpty,
              disabled: actionIds.length === 0,
              describedBy: actionIds.length ? undefined : "actor-no-actions",
              mono: true,
              width: 320,
            })}
          </>
        )}
        {takes("on_call") && (
          <>
            <Words>{F.onCallWord}</Words>
            {token("triggerCall", F.triggerCall, {
              type: "number",
              emptyLabel: F.firstCall,
              helper: F.triggerCallHelp,
              inputProps: { min: 1, step: 1 },
            })}
          </>
        )}
        {takes("words") && (
          <>
            <Words>: </Words>
            {token("triggerWords", F.triggerWords, {
              required: true,
              emptyLabel: F.triggerWordsEmpty,
              placeholder: F.triggerWordsPlaceholder,
              helper: F.triggerWordsHelp,
            })}
          </>
        )}
        {takes("turn") && (
          <>
            <Words> </Words>
            {token("triggerTurn", F.triggerTurn, {
              required: true,
              type: "number",
              emptyLabel: F.triggerTurnEmpty,
              inputProps: { min: 1, step: 1 },
            })}
          </>
        )}
        {takes("seconds") && (
          <>
            <Words>, </Words>
            {token("triggerSeconds", F.triggerSeconds, {
              required: true,
              type: "number",
              suffix: F.secondsSuffix,
              emptyLabel: F.triggerSecondsEmpty,
              inputProps: { min: 0 },
            })}
            <Words>{F.inWord}</Words>
          </>
        )}
        {takes("collection") && (
          <>
            <Words>{F.inRecordsWord}</Words>
            {token("triggerCollection", F.triggerCollection, {
              options: collections.map((one) => ({ value: one, label: one })),
              startLabel: initial.triggerCollection,
              emptyLabel: F.triggerCollectionEmpty,
              disabled: collections.length === 0,
              describedBy: collections.length ? undefined : "actor-no-records",
              mono: true,
            })}
          </>
        )}
        {takes("where") && (
          <>
            <Words>{F.matchingWord}</Words>
            {token("triggerWhere", F.triggerWhere, {
              emptyLabel: F.anyRecord,
              placeholder: F.wherePlaceholder,
              helper: F.triggerWhereHelp,
              danger: Boolean(where),
              mono: true,
            })}
          </>
        )}
        {takes("p") && (
          <>
            <Words>{F.onWord}</Words>
            {token("triggerChance", F.triggerChance, {
              required: true,
              type: "number",
              suffix: "%",
              emptyLabel: F.triggerChanceEmpty,
              helper: F.triggerChanceHelp,
              inputProps: { min: 0, max: 100, step: "any" },
            })}
            <Words>{F.ofCallsWord}</Words>
          </>
        )}
        <Words>.</Words>
      </Sentence>
      <Problems
        form={form}
        names={["mode", ...Object.values(TRIGGER_INPUTS)]}
        extra={[where && F.whereWrong(where)]}
      />
      {takes("tool") && actionIds.length === 0 && (
        <Hint id="actor-no-actions">{F.triggerToolNone}</Hint>
      )}
      {takes("collection") && collections.length === 0 && (
        <Hint id="actor-no-records">{F.triggerCollectionNone}</Hint>
      )}
    </Step>
  );
}

ActorTriggerFields.propTypes = {
  form: ACTOR_FORM_SHAPE.isRequired,
  // The cast's actor, or its `new_actor` for a new one.
  actor: PropTypes.object.isRequired,
  // The chosen way of joining's `trigger_options`.
  triggerOptions: OPTIONS_SHAPE.isRequired,
  // The trigger keys the picked kind takes, from the cast's `trigger_fields`.
  triggerKeys: PropTypes.arrayOf(PropTypes.string).isRequired,
  actionIds: PropTypes.arrayOf(PropTypes.string).isRequired,
  collections: PropTypes.arrayOf(PropTypes.string).isRequired,
};
