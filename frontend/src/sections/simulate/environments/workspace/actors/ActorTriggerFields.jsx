import PropTypes from "prop-types";
import ActorField, { ActorFieldView } from "./ActorField";
import { ACTORS_COPY } from "./actors.constants";
import { ACTOR_FORM_SHAPE, OPTIONS_SHAPE } from "./actors.shapes";
import { KEPT, presetOf, presetsFor, whereProblem, words } from "./actorUtils";

const F = ACTORS_COPY.worldActors.form;

// Comes in is a join preset over the trigger kinds the chosen way of joining offers; a preset covering several asks
// which one. Only the inputs the picked kind takes (`triggerKeys`) show. Waits and the fallback are in
// ActorFallbackFields.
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
  const presets = presetsFor(triggerOptions);
  const mode = form.value("mode");
  const current = presets.find((one) => one.id === presetOf(mode, presets));
  const several = Boolean(current) && current.kinds.length > 1;
  // Ways in this environment can't use, each with why: there is nothing for them to name.
  const missing = {
    ...(actionIds.length ? {} : { on_tool: F.kindNoActions }),
    ...(collections.length ? {} : { conditional: F.kindNoCollections }),
  };
  const usable = (preset) => preset.kinds.filter((kind) => !missing[kind]);
  // Picking a preset keeps the way already picked inside it, else the stored one, else its first usable one.
  const choosePreset = (id) => {
    if (id === KEPT) {
      form.put("mode", KEPT);
      return;
    }
    const next = presets.find((one) => one.id === id);
    if (!next || next.kinds.includes(mode)) return;
    const ways = usable(next);
    form.put("mode", ways.includes(initial.mode) ? initial.mode : ways[0]);
  };
  // "Comes in" is worked out from the trigger kind, so it is not a form value of its own.
  const presetForm = {
    ...form,
    initial: { ...initial, preset: presetOf(initial.mode, presets) },
    // With a second select, a problem with how they come in shows under that one.
    problems: several
      ? form.problems
      : { ...form.problems, preset: form.problems.mode },
  };
  const field = (name, label, extra = {}) => (
    <ActorField form={form} name={name} label={label} {...extra} />
  );
  return (
    <>
      <ActorFieldView
        form={presetForm}
        name="preset"
        value={presetOf(mode, presets)}
        onChange={(event) => choosePreset(event.target.value)}
        label={F.trigger}
        options={presets.map((one) => ({
          value: one.id,
          label: one.label || F.presets[one.id],
          ...(usable(one).length
            ? {}
            : {
                disabled: true,
                note: [...new Set(one.kinds.map((kind) => missing[kind]))].join(
                  ". ",
                ),
              }),
        }))}
        helperText={F.triggerHelp}
        startLabel={startModeLabel}
      />
      {several && (
        <ActorField
          // The stored way is listed here only when it belongs to this preset.
          form={{
            ...form,
            initial: {
              ...initial,
              mode: current.kinds.includes(initial.mode) ? initial.mode : "",
            },
          }}
          name="mode"
          label={F.presetWay}
          options={triggerOptions
            .filter((one) => current.kinds.includes(one.value))
            .map((one) =>
              missing[one.value]
                ? { ...one, disabled: true, note: missing[one.value] }
                : one,
            )}
        />
      )}
      {takes("p") &&
        field("triggerChance", F.triggerChance, {
          required: true,
          type: "number",
          helperText: F.triggerChanceHelp,
          inputProps: { min: 0, max: 100, step: "any" },
        })}
      {takes("tool") &&
        field("triggerTool", F.triggerTool, {
          required: true,
          disabled: actionIds.length === 0,
          ...(actionIds.length ? {} : { helperText: F.triggerToolNone }),
          options: actionIds.map((id) => ({ value: id, label: id })),
          startLabel: initial.triggerTool,
        })}
      {takes("on_call") &&
        field("triggerCall", F.triggerCall, {
          type: "number",
          helperText: F.triggerCallHelp,
          inputProps: { min: 1, step: 1 },
        })}
      {takes("words") &&
        field("triggerWords", F.triggerWords, {
          required: true,
          helperText: F.triggerWordsHelp,
        })}
      {takes("turn") &&
        field("triggerTurn", F.triggerTurn, {
          required: true,
          type: "number",
          inputProps: { min: 1 },
        })}
      {takes("seconds") &&
        field("triggerSeconds", F.triggerSeconds, {
          required: true,
          type: "number",
          inputProps: { min: 0 },
        })}
      {takes("collection") &&
        field("triggerCollection", F.triggerCollection, {
          required: true,
          disabled: collections.length === 0,
          ...(collections.length
            ? {}
            : { helperText: F.triggerCollectionNone }),
          options: collections.map((one) => ({ value: one, label: one })),
          startLabel: initial.triggerCollection,
        })}
      {takes("where") &&
        field("triggerWhere", F.triggerWhere, {
          error: Boolean(where),
          helperText: where || F.triggerWhereHelp,
        })}
    </>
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
