import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  MenuItem,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { KeyCap } from "src/sections/common/ux/KeyCap";
import { dsRadius } from "src/theme/ds-tokens";
import { isSameAnswer, onePressChoices } from "./ownAnswer";
import { FOCUS_SX } from "./scoreParts";
import { ShowMore, text12 } from "./ScorePart";
import { plural, valueName } from "./scoreText";

// The reader's own answer to a score, above the trace or session it is about.
// Thumbs, stars and a few categories are one press, or the keys 1 to 9;
// several choices, a number and words are filled in and saved. Where the score
// takes a comment, one line says why.

const NONE = { value: null, values: [], text: "" };
const THUMBS = {
  up: ["solar:like-linear", "solar:like-bold"],
  down: ["solar:dislike-linear", "solar:dislike-bold"],
};
const STAR = ["solar:star-linear", "solar:star-bold"];

// Fields, and the labels of the session screen's own form ([data-field]): in
// that a digit answers the label one is on.
const isTyping = (event) =>
  event.defaultPrevented ||
  event.altKey ||
  event.ctrlKey ||
  event.metaKey ||
  event.shiftKey ||
  Boolean(
    event.target.closest?.(
      "input, textarea, select, [contenteditable=true], [role=listbox], [role=menu], [data-field]",
    ),
  );

/** The keys 1 to 9 press the choices, wherever the focus is but in a field.
 * The project's tabs listen for them too: whoever answers does not leave, by
 * a key that is no choice either. */
function useChoiceKeys(choices, onAnswer) {
  useEffect(() => {
    const onKeyDown = (event) => {
      if (isTyping(event) || !/^[1-9]$/.test(event.key)) return;
      event.preventDefault();
      event.stopPropagation();
      const choice = choices?.[event.key - 1];
      // One held down is one answer.
      if (choice && !event.repeat) onAnswer(choice);
    };
    document.addEventListener("keydown", onKeyDown, true);
    return () => document.removeEventListener("keydown", onKeyDown, true);
  }, [choices, onAnswer]);
}

/** In place of the answer for a reader who may give none: the digits do not
 * lead to another tab of the project from here either. */
export function NoAnswer() {
  useChoiceKeys(null);
  return null;
}

/** In place of the answer where it could not be read what the reader said
 * before: one given now would take the place of that, unseen. */
export function UnreadAnswer({ onRetry }) {
  useChoiceKeys(null);
  return (
    <Typography
      role="alert"
      component="div"
      sx={{ ...text12, color: "text.secondary" }}
    >
      What you may have answered here before could not be read.{" "}
      <ShowMore onClick={onRetry} isInline>
        Try again
      </ShowMore>
    </Typography>
  );
}
UnreadAnswer.propTypes = { onRetry: PropTypes.func.isRequired };

function Choice({ name, digit, isOn, isPressed, icons, onClick }) {
  return (
    <ButtonBase
      aria-pressed={isPressed}
      aria-label={name}
      aria-keyshortcuts={digit ? String(digit) : undefined}
      onClick={onClick}
      sx={{
        ...text12,
        height: 28,
        minWidth: 28,
        px: icons ? 0.5 : 1,
        gap: 0.5,
        borderRadius: `${dsRadius.sm}px`,
        border: "1px solid",
        borderColor: icons
          ? "transparent"
          : isPressed
            ? "text.primary"
            : "divider",
        fontWeight: isPressed ? 600 : 400,
        color: isOn ? "text.primary" : "text.secondary",
        "@media (pointer: coarse)": { height: 40, minWidth: 40 },
        "&:hover": { bgcolor: "action.hover", color: "text.primary" },
        ...FOCUS_SX,
      }}
    >
      {icons ? <Iconify icon={icons[isOn ? 1 : 0]} width={16} /> : name}
      {digit && (
        // A key to press, and by its frame no count of answers.
        <Box
          component="span"
          aria-hidden
          sx={{
            display: "inline-flex",
            // The keys are for those who have some.
            "@media (hover: none)": { display: "none" },
          }}
        >
          <KeyCap
            sx={{
              minWidth: 16,
              height: 16,
              px: 0.25,
              fontSize: 10,
              lineHeight: 1,
              color: "text.secondary",
            }}
          >
            {digit}
          </KeyCap>
        </Box>
      )}
    </ButtonBase>
  );
}
Choice.propTypes = {
  name: PropTypes.string.isRequired,
  digit: PropTypes.number,
  isOn: PropTypes.bool,
  isPressed: PropTypes.bool,
  icons: PropTypes.array,
  onClick: PropTypes.func.isRequired,
};

/** Several choices, a number or words: `draft` is what is filled in. */
function Fields({ label, form, scale, draft, setDraft, onEnter }) {
  const name = `Your answer to ${label.name}`;
  if (label.type === "categorical" && form?.multi_choice)
    return (form.choices ?? []).map((choice) => {
      const isPicked = draft.values.includes(choice);
      return (
        <Choice
          key={choice}
          name={choice}
          isOn={isPicked}
          isPressed={isPicked}
          onClick={() =>
            setDraft({
              ...NONE,
              // In the order of the options, whichever was pressed first.
              values: form.choices.filter((one) =>
                one === choice ? !isPicked : draft.values.includes(one),
              ),
            })
          }
        />
      );
    });
  const field = {
    size: "small",
    onKeyDown: (event) => {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        onEnter();
      }
    },
  };
  if (label.type === "categorical")
    return (
      <TextField
        select
        size="small"
        value={draft.values[0] ?? ""}
        onChange={(event) =>
          setDraft({ ...NONE, values: [event.target.value] })
        }
        SelectProps={{ SelectDisplayProps: { "aria-label": name } }}
        sx={{ minWidth: 160 }}
      >
        {(form?.choices ?? []).map((choice) => (
          <MenuItem key={choice} value={choice}>
            {choice}
          </MenuItem>
        ))}
      </TextField>
    );
  if (label.type === "numeric")
    return (
      <TextField
        {...field}
        type="number"
        value={draft.value ?? ""}
        onChange={(event) =>
          setDraft({
            ...NONE,
            value:
              event.target.value === "" ? null : Number(event.target.value),
          })
        }
        placeholder={
          scale?.min != null && scale?.max != null
            ? `${scale.min} to ${scale.max}`
            : undefined
        }
        inputProps={{
          "aria-label": name,
          min: scale?.min ?? undefined,
          max: scale?.max ?? undefined,
          step: form?.step ?? "any",
        }}
        sx={{ width: 110 }}
      />
    );
  return (
    <TextField
      {...field}
      multiline
      maxRows={4}
      value={draft.text}
      onChange={(event) => setDraft({ ...NONE, text: event.target.value })}
      inputProps={{ "aria-label": name }}
      sx={{ flex: "1 1 260px", maxWidth: 520 }}
    />
  );
}

Fields.propTypes = {
  label: PropTypes.object.isRequired,
  form: PropTypes.object,
  scale: PropTypes.object,
  draft: PropTypes.object.isRequired,
  setDraft: PropTypes.func.isRequired,
  onEnter: PropTypes.func.isRequired,
};

const isFilled = (type, { value, values, text }, scale) => {
  if (type === "numeric")
    return (
      value != null &&
      Number.isFinite(value) &&
      (scale?.min == null || value >= scale.min) &&
      (scale?.max == null || value <= scale.max)
    );
  return type === "text" ? Boolean(text.trim()) : values.length > 0;
};

/**
 * `own` is the reader's answer as it is saved ({ value, values, text,
 * comment }), null for none; `onAnswer(answer, comment)` saves one.
 */
export default function OwnAnswer({
  label,
  form,
  scale,
  own,
  onAnswer,
  isBusy,
}) {
  const saved = own ?? null;
  const [draft, setDraft] = useState({ ...NONE, ...saved });
  const [comment, setComment] = useState(saved?.comment ?? "");
  // What was saved before is read after the trace is open: it fills the
  // fields unless something is in them.
  const [known, setKnown] = useState(saved);
  if (JSON.stringify(saved) !== JSON.stringify(known)) {
    setKnown(saved);
    if (isSameAnswer(draft, { ...NONE, ...known }))
      setDraft({ ...NONE, ...saved });
    if (comment === (known?.comment ?? "")) setComment(saved?.comment ?? "");
  }
  const choices = onePressChoices(label, form, scale);
  const takesComment = Boolean(form?.allow_notes) && label.type !== "text";
  // One who goes fast presses before that is read: the press waits for it.
  const [waiting, setWaiting] = useState(null);
  const answer = (choice) => {
    if (isBusy) setWaiting(choice);
    else onAnswer(choice, comment.trim());
  };
  useEffect(() => {
    if (!waiting || isBusy) return;
    setWaiting(null);
    onAnswer(waiting, comment.trim());
  }, [waiting, isBusy, onAnswer, comment]);
  useChoiceKeys(choices, answer);
  const canSave = !choices && isFilled(label.type, draft, scale);
  const isNewComment =
    takesComment && saved && comment.trim() !== (saved.comment ?? "");
  const saveFields = () => {
    if (canSave) answer(draft);
  };
  const saveComment = () => {
    if (!choices) saveFields();
    else if (isNewComment) answer(saved);
  };
  const isOn = (choice) =>
    label.type === "star"
      ? (saved?.value ?? 0) >= choice.value
      : isSameAnswer(saved, choice);
  return (
    <Box
      role="group"
      aria-label={`Your answer to ${label.name}`}
      sx={{
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        gap: 0.5,
      }}
    >
      <Typography sx={{ ...text12, color: "text.secondary", mr: 0.5 }}>
        {saved ? "You said" : "Your answer"}
      </Typography>
      {choices ? (
        choices.map((choice, index) => {
          const [vote] = choice.values;
          return (
            <Choice
              key={vote ?? choice.value}
              name={
                label.type === "star"
                  ? plural(choice.value, "star")
                  : valueName(label.type, vote)
              }
              digit={index < 9 ? index + 1 : undefined}
              icons={
                label.type === "star"
                  ? STAR
                  : label.type === "thumbs_up_down"
                    ? THUMBS[vote]
                    : undefined
              }
              isOn={isOn(choice)}
              isPressed={isSameAnswer(saved, choice)}
              onClick={() => answer(choice)}
            />
          );
        })
      ) : (
        <Fields
          label={label}
          form={form}
          scale={scale}
          draft={draft}
          setDraft={setDraft}
          onEnter={saveFields}
        />
      )}
      {takesComment && (
        <TextField
          size="small"
          value={comment}
          onChange={(event) => setComment(event.target.value)}
          onKeyDown={(event) => {
            if (event.key !== "Enter") return;
            event.preventDefault();
            saveComment();
          }}
          placeholder="Why (optional)"
          inputProps={{ "aria-label": "Why", maxLength: 2000 }}
          sx={{ width: { xs: 1, sm: 240 }, ml: { sm: 0.5 } }}
        />
      )}
      {(!choices || isNewComment) && (
        <Button
          size="small"
          variant="outlined"
          disabled={isBusy || (!choices && !canSave)}
          onClick={choices ? saveComment : saveFields}
        >
          Save
        </Button>
      )}
    </Box>
  );
}
OwnAnswer.propTypes = {
  label: PropTypes.object.isRequired,
  form: PropTypes.object,
  scale: PropTypes.object,
  own: PropTypes.object,
  onAnswer: PropTypes.func.isRequired,
  isBusy: PropTypes.bool,
};
