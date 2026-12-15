import PropTypes from "prop-types";
import { ACTORS_COPY } from "./actors.constants";
import { ACTOR_FORM_SHAPE, OPTIONS_SHAPE } from "./actors.shapes";
import { fallbackActs, fallbackKey, parsedArguments } from "./actorUtils";
import { FieldToken, Problems, Sentence, Step, Words } from "./ActorSentence";

const F = ACTORS_COPY.worldActors.form;

// If they go quiet: how long the world waits for them and what happens when they don't answer.
export default function ActorFallbackFields({
  form,
  actor,
  fallbackWords,
  others,
}) {
  const fallbackOptions = [
    ...fallbackWords.map((one) => ({
      value: fallbackKey({ kind: one.value, value: one.value }),
      // "Nothing happens" reads "then nothing happens" in the sentence.
      label: one.label.charAt(0).toLowerCase() + one.label.slice(1),
    })),
    ...form.value("permitted").map((id) => ({
      value: fallbackKey({ kind: "action", value: id }),
      label: F.takesAction(id),
    })),
    ...others.map((one) => ({
      value: fallbackKey({ kind: "actor", value: one.id }),
      label: F.answeredBy(one.name || one.id),
    })),
  ];
  const acts = fallbackActs(form.value("fallback"));
  const argumentsWrong =
    acts && parsedArguments(form.value("fallback_arguments")) === null
      ? F.fallbackArgumentsWrong
      : "";
  // 0 waits as long as the call lasts, as empty does.
  const timeout = form.value("timeout");
  return (
    <Step n={3} label={F.ifQuiet}>
      <Sentence>
        <Words>{F.worldWaits}</Words>
        <FieldToken
          form={form}
          name="timeout"
          label={F.timeout}
          type="number"
          suffix={F.secondsSuffix}
          emptyLabel={F.asLongAsCall}
          helper={F.timeoutHelp}
          inputProps={{ min: 0 }}
          {...(Number(timeout) === 0 && String(timeout ?? "") !== ""
            ? { shownAs: F.asLongAsCall }
            : {})}
        />
        <Words>{F.thenWord}</Words>
        <FieldToken
          form={form}
          name="fallback"
          label={F.fallback}
          options={fallbackOptions}
          startLabel={actor.fallback.label}
          sentenceCase={false}
          width={320}
        />
        {acts && (
          <>
            <Words>{F.takenWithWord}</Words>
            <FieldToken
              form={form}
              name="fallback_arguments"
              label={F.fallbackArguments}
              emptyLabel={F.itsOwnValues}
              placeholder={F.argumentsPlaceholder}
              helper={F.fallbackArgumentsHelp}
              danger={Boolean(argumentsWrong)}
              mono
            />
          </>
        )}
        <Words>.</Words>
      </Sentence>
      <Problems
        form={form}
        names={["timeout", "fallback", "fallback_arguments"]}
        extra={[argumentsWrong]}
      />
    </Step>
  );
}

ActorFallbackFields.propTypes = {
  form: ACTOR_FORM_SHAPE.isRequired,
  // The cast's actor, or its `new_actor` for a new one.
  actor: PropTypes.object.isRequired,
  // Fallbacks that are neither an action nor an actor.
  fallbackWords: OPTIONS_SHAPE.isRequired,
  others: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, name: PropTypes.string }),
  ).isRequired,
};
