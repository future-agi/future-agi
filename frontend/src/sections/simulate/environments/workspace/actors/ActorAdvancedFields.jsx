import PropTypes from "prop-types";
import { Box, Button, Collapse, Fade, useMediaQuery } from "@mui/material";
import Iconify from "src/components/iconify";
import { ACTORS_COPY } from "./actors.constants";
import { ACTOR_FORM_SHAPE } from "./actors.shapes";
import { FieldToken, Hint, Problems, Sentence, Words } from "./ActorSentence";

const F = ACTORS_COPY.worldActors.form;

// What most actors leave empty, folded until asked for: their own aim, what they may agree to and keep to
// themselves, who brings them in, and the model they are played on.
export default function ActorAdvancedFields({
  form,
  open,
  onToggle,
  others,
  actorModels,
}) {
  const startParent = form.initial.parent;
  const still = useMediaQuery("(prefers-reduced-motion: reduce)");
  const token = (name, label, extra = {}) => (
    <FieldToken form={form} name={name} label={label} {...extra} />
  );
  return (
    <div>
      <Button
        size="small"
        aria-expanded={open}
        onClick={onToggle}
        endIcon={
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={12}
            sx={{
              transform: open ? "rotate(180deg)" : "none",
              transition: (theme) => theme.transitions.create("transform"),
              "@media (prefers-reduced-motion: reduce)": { transition: "none" },
            }}
          />
        }
        sx={{ ml: -1, color: "text.secondary", fontWeight: 500 }}
      >
        {F.advanced}
      </Button>
      {/* The sentences fade in while the space opens, so nothing pops in. */}
      <Collapse in={open} timeout={still ? 0 : "auto"} sx={{ flexShrink: 0 }}>
        <Fade in={open} timeout={still ? 0 : undefined}>
          <Box sx={{ pt: 1 }}>
            <Sentence>
              <Words>{F.pushFor}</Words>
              {token("goal", F.goal, {
                multiline: true,
                emptyLabel: F.goalEmpty,
                placeholder: F.goalPlaceholder,
                helper: F.goalHelp,
              })}
              <Words>.</Words>
            </Sentence>
            <Sentence>
              <Words>{F.mayAgreeWords}</Words>
              {token("may_agree", F.mayAgree, {
                multiline: true,
                emptyLabel: F.mayAgreeEmpty,
                placeholder: F.mayAgreePlaceholder,
              })}
              <Words>{F.andKeep}</Words>
              {token("private", F.private, {
                multiline: true,
                emptyLabel: F.privateEmpty,
                placeholder: F.privatePlaceholder,
              })}
              <Words>{F.toThemselves}</Words>
            </Sentence>
            {(others.length > 0 || startParent) && (
              <Sentence>
                <Words>{F.broughtInBy}</Words>
                {token("parent", F.parent, {
                  options: [
                    { value: "", label: F.nobody },
                    ...others.map((one) => ({
                      value: one.id,
                      label: one.name || one.id,
                    })),
                  ],
                  note: F.parentHelp,
                  startLabel: startParent,
                  sentenceCase: false,
                })}
                <Words>.</Words>
              </Sentence>
            )}
            {actorModels.length > 0 && (
              <Sentence>
                <Words>{F.playedOn}</Words>
                {token("model", F.model, {
                  options: [
                    { value: "", label: F.environmentModel },
                    ...actorModels.map((one) => ({ value: one, label: one })),
                  ],
                  note: F.modelHelp,
                  startLabel: form.initial.model,
                  sentenceCase: false,
                })}
                <Words>.</Words>
              </Sentence>
            )}
            <Problems
              form={form}
              names={["goal", "may_agree", "private", "parent", "model"]}
            />
            <Hint>{F.moreDetailsHelp}</Hint>
          </Box>
        </Fade>
      </Collapse>
    </div>
  );
}

ActorAdvancedFields.propTypes = {
  form: ACTOR_FORM_SHAPE.isRequired,
  open: PropTypes.bool.isRequired,
  onToggle: PropTypes.func.isRequired,
  others: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, name: PropTypes.string }),
  ).isRequired,
  actorModels: PropTypes.arrayOf(PropTypes.string).isRequired,
};
