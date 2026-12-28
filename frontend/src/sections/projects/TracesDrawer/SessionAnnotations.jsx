import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, IconButton, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  categoricalOptions,
  DEFAULT_STARS,
  formatNumber,
  numericRule,
  valueProblem,
} from "src/sections/annotations/queues/utils/label-rules";
import { isLabelValueEmpty } from "src/sections/annotations/queues/utils/label-value";
import { Press } from "./reader/ReaderParts";
import { inWords } from "./reader/words";
import { kbdSx } from "./screenStyles";

// What people say about a session. The answers they gave stand in the left
// column; the form in which one gives them takes the place of that column, so
// the words stay where they are.

const starsOf = (settings) => Number(settings?.no_of_stars) || DEFAULT_STARS;

/** An answer in short: "4 of 5", "Yes", "Partly resolved". */
function answerWords({ type, settings, value }) {
  if (value === null || value === undefined) return "";
  if (type === "star") return `${value.rating} of ${starsOf(settings)}`;
  if (type === "thumbs_up_down") return value.value === "up" ? "Yes" : "No";
  if (type === "categorical") return [value.selected].flat().join(", ");
  if (type === "text") return value.text ?? "";
  return String(value.value ?? "");
}

/** The answers that were given, by whom. Nothing while there are none. */
export function GivenAnswers({ given }) {
  if (!given.length) return null;
  const who = [...new Set(given.map((one) => one.who))];
  return (
    <section
      className="given"
      aria-label="Annotations"
      data-testid="session-annotations"
    >
      <h3>
        Annotations
        <span>{` by ${inWords(who)}`}</span>
      </h3>
      <dl>
        {given.map((one) => (
          <div className="row" key={one.key}>
            <dt title={one.name}>{one.name}</dt>
            <dd dir="auto">
              {answerWords(one)}
              {/* Whose it is, where more than one answered. */}
              {who.length > 1 && (
                <span className="note1">{`by ${one.who}`}</span>
              )}
              {one.notes && <span className="note1">{one.notes}</span>}
            </dd>
          </div>
        ))}
      </dl>
    </section>
  );
}
GivenAnswers.propTypes = { given: PropTypes.array.isRequired };

const Key = ({ children }) => (
  <Box component="kbd" sx={kbdSx} aria-hidden="true">
    {children}
  </Box>
);
Key.propTypes = { children: PropTypes.node };

// ---- One label ----

const isOn = (on) => ({ className: on ? "on" : undefined, "aria-pressed": on });

function Stars({ label, value, onAnswer }) {
  const most = starsOf(label.settings);
  const now = value?.rating ?? 0;
  return (
    <div className="stars" role="group" aria-label={label.name}>
      {Array.from({ length: most }, (_, k) => (
        <Press
          key={k}
          data-choice=""
          className={now > k ? "on" : ""}
          aria-pressed={now === k + 1}
          aria-label={`${k + 1} of ${most}`}
          onClick={() => onAnswer({ rating: k + 1 })}
        >
          <Iconify
            icon={now > k ? "solar:star-bold" : "solar:star-linear"}
            width={18}
          />
          {k < 9 && <Key>{k + 1}</Key>}
        </Press>
      ))}
    </div>
  );
}

const THUMBS = [
  { value: "up", name: "Yes", icon: "solar:like-linear" },
  { value: "down", name: "No", icon: "solar:dislike-linear" },
];
function YesNo({ label, value, onAnswer }) {
  return (
    <div className="yesno" role="group" aria-label={label.name}>
      {THUMBS.map((one, k) => (
        <Press
          key={one.value}
          data-choice=""
          {...isOn(value?.value === one.value)}
          onClick={() => onAnswer({ value: one.value })}
        >
          <Iconify icon={one.icon} width={16} />
          {one.name}
          <Key>{k + 1}</Key>
        </Press>
      ))}
    </div>
  );
}

function Options({ label, value, onAnswer }) {
  const several = Boolean(label.settings?.multi_choice);
  const chosen = [value?.selected ?? []].flat();
  return (
    <div
      className="opts"
      role={several ? "group" : "radiogroup"}
      aria-label={label.name}
    >
      {categoricalOptions(label.settings).map((option, k) => {
        const on = chosen.includes(option);
        let next = [option];
        if (several) {
          next = on
            ? chosen.filter((one) => one !== option)
            : [...chosen, option];
        }
        return (
          <Press
            key={option}
            data-choice=""
            role={several ? "checkbox" : "radio"}
            aria-checked={on}
            onClick={() => onAnswer({ selected: next })}
          >
            <i className={several ? "dot box" : "dot"}>
              {several && on && (
                <Iconify icon="solar:check-linear" width={12} />
              )}
            </i>
            <span dir="auto">{option}</span>
            {k < 9 && <Key>{k + 1}</Key>}
          </Press>
        );
      })}
    </div>
  );
}

/** What stands in a field: what is stored, until somebody types there. Then it
 * is theirs until it is `done`, whatever is read meanwhile. */
function useTyped(stored) {
  const [typed, setTyped] = useState(null);
  return {
    text: typed ?? stored,
    onChange: (event) => setTyped(event.target.value),
    done: () => setTyped(null),
  };
}

// A text or a number is kept once one leaves its field, and only when it fits
// what the label asks for.
function Typed({ label, value, onSet }) {
  const number = label.type === "numeric";
  const { text, onChange, done } = useTyped(
    String((number ? value?.value : value?.text) ?? ""),
  );
  const [problem, setProblem] = useState("");
  const read = () => (number ? { value: text.trim() } : { text });
  const leave = () => {
    const next = read();
    if (number && text.trim() !== "") next.value = Number(text);
    if (number && text.trim() === "") next.value = null;
    const wrong = isLabelValueEmpty(label.type, next)
      ? null
      : valueProblem(label, next);
    setProblem(wrong?.text ?? "");
    if (wrong) return;
    onSet(next);
    done();
  };
  const Tag = number ? "input" : "textarea";
  const { min, max, step } = numericRule(label.settings);
  return (
    <>
      <Tag
        value={text}
        aria-label={label.name}
        aria-invalid={Boolean(problem)}
        onChange={onChange}
        onBlur={leave}
        {...(number
          ? {
              type: "number",
              className: "number1",
              min,
              max,
              step,
              placeholder: `${formatNumber(min)} to ${formatNumber(max)}`,
              onKeyDown: (event) => event.key === "Enter" && leave(),
            }
          : {
              rows: 2,
              placeholder: label.settings?.placeholder || "Enter text...",
            })}
      />
      {problem && (
        <p className="failed" role="alert">
          {problem}
        </p>
      )}
    </>
  );
}
const inputProps = {
  label: PropTypes.object.isRequired,
  value: PropTypes.object,
};
Stars.propTypes = { ...inputProps, onAnswer: PropTypes.func.isRequired };
YesNo.propTypes = Stars.propTypes;
Options.propTypes = Stars.propTypes;
Typed.propTypes = { ...inputProps, onSet: PropTypes.func.isRequired };

const INPUTS = { star: Stars, thumbs_up_down: YesNo, categorical: Options };

function Field({ label, place, of, held, on }) {
  const [noting, setNoting] = useState(false);
  const notes = held?.notes ?? "";
  const { text, onChange, done } = useTyped(notes);
  const Input = INPUTS[label.type];
  const hasNote = noting || Boolean(notes);
  return (
    <div
      className={label.type === "star" ? "field starred" : "field"}
      data-field={label.id}
      tabIndex={0}
      role="group"
      aria-label={`${label.name}, label ${place + 1} of ${of}`}
    >
      <div className="asked">
        <span dir="auto">{label.name}</span>
        {label.allow_notes && !hasNote && (
          <Press className="text" onClick={() => setNoting(true)}>
            Add note
          </Press>
        )}
      </div>
      {label.description && (
        <p className="about1" dir="auto">
          {label.description}
        </p>
      )}
      {Input ? (
        <Input
          label={label}
          value={held?.value}
          onAnswer={(value) => on.answer(label, value)}
        />
      ) : (
        <Typed
          label={label}
          value={held?.value}
          onSet={(value) => on.set(label, value)}
        />
      )}
      {hasNote && (
        <textarea
          className="notes1"
          rows={2}
          // It was asked for with one press.
          autoFocus={noting}
          value={text}
          placeholder="Add notes for this label..."
          aria-label={`Note for ${label.name}`}
          onChange={onChange}
          onBlur={() => {
            on.note(label, text);
            done();
          }}
        />
      )}
      {held?.state === "failed" && (
        <p className="failed" role="alert">
          This answer could not be saved.
          <Press className="ref" onClick={() => on.retry(label)}>
            Retry
          </Press>
        </p>
      )}
    </div>
  );
}
Field.propTypes = {
  label: PropTypes.object.isRequired,
  place: PropTypes.number.isRequired,
  of: PropTypes.number.isRequired,
  held: PropTypes.object,
  on: PropTypes.object.isRequired,
};

// The longest a double click takes.
const DOUBLE_CLICK_MS = 600;
/** Whether this is the second click of the double click on Annotate that asked
 * for the form. It is meant for nothing that stands there by then. `openedAt`:
 * a ref, see AnnotationForm. */
export const isSecondClick = (event, openedAt) =>
  event?.detail > 1 && Date.now() - openedAt.current < DOUBLE_CLICK_MS;

/**
 * The label form. A digit answers the label one is on and goes to the next;
 * the arrows go from label to label. `children` stands under the labels, where
 * it moves none of them when it comes later: what is said there of a reading
 * that is hidden meanwhile.
 */
export function AnnotationForm({
  sessionId,
  unit = "session",
  labels,
  answers,
  hasNext,
  openedAt,
  onNext,
  onClose,
  onAddLabel,
  children,
}) {
  const box = useRef(null);
  const isReady = answers.state === "ready";
  const fields = () => [...box.current.querySelectorAll("[data-field]")];
  // The form holds the focus: when it opens, and in the next session at its
  // first label again.
  useEffect(() => {
    fields()[0]?.focus({ preventScroll: true });
  }, [sessionId]);
  // Annotate stood where Next session or Done is until the form opened.
  const pressed = (go) => (event) => {
    if (!isSecondClick(event, openedAt)) go();
  };
  const onKeyDown = (event) => {
    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      event.preventDefault();
      // What still stands in a field is kept first.
      document.activeElement?.blur?.();
      if (hasNext) onNext();
      else onClose();
      return;
    }
    const field = event.target.closest?.("[data-field]");
    const typing = /^(INPUT|TEXTAREA)$/.test(event.target.tagName);
    if (!field || typing || event.altKey || event.ctrlKey || event.metaKey) {
      return;
    }
    const all = fields();
    const at = all.indexOf(field);
    const digit = isReady ? Number(event.key) : 0;
    const choice =
      digit >= 1 && field.querySelectorAll("[data-choice]")[digit - 1];
    if (choice) {
      event.preventDefault();
      const on =
        choice.getAttribute("aria-pressed") ??
        choice.getAttribute("aria-checked");
      const several = choice.getAttribute("role") === "checkbox";
      if (several || on !== "true") choice.click();
      if (!several) (all[at + 1] ?? field).focus({ preventScroll: false });
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      all[at + (event.key === "ArrowDown" ? 1 : -1)]?.focus();
    }
  };
  const held = labels.map((label) => answers.answerOf(label.id));
  const filled = held.filter((one) => one?.value).length;
  const saving = held.some((one) => one?.state === "saving");
  const failed = held.filter((one) => one?.state === "failed").length;
  let kept = "Saved as you answer";
  if (answers.state === "loading") kept = "Loading your answers";
  else if (answers.state === "failed") {
    kept = (
      <>
        {"Your answers could not be loaded. "}
        <Press
          className="ref"
          onClick={() => {
            // The button goes, and the keys stay the form's.
            fields()[0]?.focus({ preventScroll: true });
            answers.readAgain();
          }}
        >
          Retry
        </Press>
      </>
    );
  } else if (failed) kept = `${failed} not saved`;
  else if (filled) {
    kept = `${filled} of ${labels.length} answered, ${saving ? "saving" : "saved"}`;
  }
  return (
    <section
      ref={box}
      className="claim ann"
      aria-labelledby="session-annotate"
      data-testid="session-annotate-form"
      onKeyDown={onKeyDown}
    >
      <div className="read">
        <div className="anh">
          <h2 id="session-annotate">Annotations</h2>
          <Tooltip title="Close annotations (A)" arrow>
            <IconButton aria-label="Close annotations" onClick={onClose}>
              <Iconify icon="solar:close-linear" width={16} />
            </IconButton>
          </Tooltip>
        </div>
        <p className="lead2">{`Your answers about this ${unit}.`}</p>
        {/* It takes no answer while it is not known what was answered. */}
        <fieldset className="fields" disabled={!isReady}>
          {labels.map((label, k) => (
            <Field
              key={`${sessionId}:${label.id}`}
              label={label}
              place={k}
              of={labels.length}
              held={held[k]}
              on={answers}
            />
          ))}
        </fieldset>
        <Press className="text add" onClick={onAddLabel}>
          <Iconify icon="solar:add-linear" width={12} />
          Add label
        </Press>
        {children}
      </div>
      <div className="ways">
        <div className="actions">
          {hasNext ? (
            <Tooltip title="J, or ⌘ Enter" arrow describeChild>
              <Button
                variant="contained"
                color="primary"
                size="medium"
                onClick={pressed(onNext)}
              >
                Next session
              </Button>
            </Tooltip>
          ) : (
            <Button
              variant="outlined"
              color="inherit"
              size="medium"
              onClick={pressed(onClose)}
            >
              Done
            </Button>
          )}
          <span
            className="kept1"
            aria-live="polite"
            data-testid="session-annotate-kept"
          >
            {kept}
          </span>
        </div>
      </div>
    </section>
  );
}
AnnotationForm.propTypes = {
  sessionId: PropTypes.string.isRequired,
  unit: PropTypes.string,
  labels: PropTypes.array.isRequired,
  answers: PropTypes.object.isRequired,
  hasNext: PropTypes.bool,
  // A ref: when a press opened the form, which goes on from session to session.
  openedAt: PropTypes.shape({ current: PropTypes.number }).isRequired,
  onNext: PropTypes.func,
  onClose: PropTypes.func.isRequired,
  onAddLabel: PropTypes.func.isRequired,
  children: PropTypes.node,
};
