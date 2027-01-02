import PropTypes from "prop-types";
import {
  useRef,
  useState,
  useEffect,
  useCallback,
  forwardRef,
  useImperativeHandle,
} from "react";
import {
  Box,
  Button,
  Checkbox,
  Radio,
  Slider,
  Stack,
  TextField,
  Typography,
  ButtonBase,
  useTheme,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { useNumberDraft } from "src/sections/annotations/queues/drafts/useNumberDraft";
import NumberRule from "src/sections/annotations/queues/drafts/NumberRule";
import { valueProblem } from "src/sections/annotations/queues/utils/label-rules";
import {
  isLabelValueEmpty,
  isSameLabelValue,
} from "src/sections/annotations/queues/utils/label-value";

// Prevent modifier-key combos (such as Ctrl/Cmd+Enter submit or Ctrl/Cmd+Space)
// from toggling focused choice controls while keeping plain Enter/Space intact.
const hasActivationModifier = (event) =>
  Boolean(event?.ctrlKey || event?.metaKey || event?.altKey);

const isActivationKey = (key) =>
  key === "Enter" || key === " " || key === "Spacebar";

const isModifiedKeyActivation = (event) =>
  hasActivationModifier(event) &&
  (event.type === "keydown" || event.type === "keyup" || event.detail === 0);

const preventModifiedKeyActivation = (event) => {
  if (hasActivationModifier(event) && isActivationKey(event.key)) {
    event.preventDefault();
  }
};

const handleOptionClick = (callback) => (event) => {
  if (isModifiedKeyActivation(event)) return;
  callback(event);
};

const LABEL_COLORS = {
  // eslint-disable-next-line no-restricted-syntax -- ds: encoding (annotation label type)
  star: "#d26464",
  // eslint-disable-next-line no-restricted-syntax -- ds: encoding (annotation label type)
  categorical: "#2e9469",
  // eslint-disable-next-line no-restricted-syntax -- ds: encoding (annotation label type)
  numeric: "#5278c7",
  // eslint-disable-next-line no-restricted-syntax -- ds: encoding (annotation label type)
  text: "#8067c9",
  // eslint-disable-next-line no-restricted-syntax -- ds: encoding (annotation label type)
  thumbs_up_down: "#b7772a",
};

const Kbd = ({ children }) => (
  <Box
    component="kbd"
    sx={{
      display: "inline-flex",
      alignItems: "center",
      justifyContent: "center",
      minWidth: 18,
      height: 18,
      px: 0.5,
      borderRadius: "4px",
      bgcolor: "action.hover",
      border: "1px solid",
      borderColor: "divider",
      fontSize: 11,
      fontWeight: 600,
      fontFamily: "inherit",
      color: "text.secondary",
      lineHeight: 1,
    }}
  >
    {children}
  </Box>
);

export default function LabelInput({
  label,
  value,
  loadedValue,
  onChange,
  index,
  focused,
  hasError,
  textFlushRef,
  entryRef,
  labelNotes,
  onLabelNotesChange,
}) {
  const { type, settings = {} } = label;
  const { palette } = useTheme();
  const color = LABEL_COLORS[type] || palette.text.disabled;
  const inputRef = useRef(null);
  // Why a filled value does not fit the label's limits: said quietly while
  // it is the answer the item was opened with (the limits changed since it
  // was saved), and as an error once another value that breaks them was
  // refused. Numbers say it in their own rule line.
  const kept = isSameLabelValue(type, loadedValue, value);
  const fitProblem =
    type !== "numeric" && !isLabelValueEmpty(type, value) && (kept || hasError)
      ? valueProblem(label, value)
      : null;
  const fitIsError = Boolean(fitProblem) && hasError && !kept;
  // "(required)" means the field is empty; a refused filled field names its
  // problem under the input instead.
  const missing = hasError && isLabelValueEmpty(type, value);

  return (
    <Box
      sx={{
        borderRadius: "4px",
        bgcolor: (theme) =>
          alpha(color, theme.palette.mode === "dark" ? 0.07 : 0.045),
        border: "1px solid",
        borderColor: (theme) =>
          hasError
            ? alpha(theme.palette.error.main, 0.55)
            : focused
              ? alpha(color, 0.5)
              : theme.palette.divider,
        transition: "border-color 0.15s, box-shadow 0.15s",
        boxShadow: (theme) =>
          hasError
            ? `0 0 0 2px ${alpha(theme.palette.error.main, 0.16)}`
            : focused
              ? `0 0 0 2px ${alpha(color, theme.palette.mode === "dark" ? 0.18 : 0.12)}`
              : "none",
        overflow: "hidden",
      }}
    >
      {/* Label header */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.75,
          px: 1.5,
          pt: 1.25,
          pb: 0.5,
        }}
      >
        <Box
          sx={{
            width: 3,
            height: 14,
            borderRadius: "4px",
            bgcolor: hasError ? "error.main" : color,
            flexShrink: 0,
            transition: "bgcolor 0.15s",
          }}
        />
        <Typography
          variant="body2"
          fontWeight={600}
          color={hasError ? "error.main" : "text.primary"}
          sx={{ flex: 1, lineHeight: 1.3, transition: "color 0.15s" }}
        >
          {label.name}
          <Typography component="span" color="error.main" sx={{ ml: 0.25 }}>
            *
          </Typography>
          {missing && (
            <Typography
              component="span"
              color="error.main"
              sx={{ ml: 0.5, fontWeight: 500 }}
            >
              (required)
            </Typography>
          )}
        </Typography>
        {typeof index === "number" && (
          <Box
            sx={{
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              minWidth: 24,
              height: 24,
              borderRadius: "50%",
              border: "1px solid",
              borderColor: "border.default",
              bgcolor: "background.neutral",
              color: "text.secondary",
              fontSize: 11,
              fontWeight: 600,
              flexShrink: 0,
            }}
          >
            {index + 1}
          </Box>
        )}
      </Box>

      {label.description && (
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ px: 1.5, pb: 0.5, display: "block", lineHeight: 1.3 }}
        >
          {label.description}
        </Typography>
      )}

      {/* Input area */}
      <Box sx={{ px: 1.5, pb: 1.5, pt: 0.5 }}>
        {type === "star" && (
          <StarInput
            value={value}
            settings={settings}
            onChange={onChange}
            focused={focused}
          />
        )}

        {type === "categorical" && (
          <CategoricalInput
            settings={settings}
            value={value?.selected || []}
            onChange={(selected) => onChange({ selected })}
            focused={focused}
          />
        )}

        {type === "numeric" && (
          <NumericInput
            name={label.name}
            settings={settings}
            value={value?.value ?? null}
            onChange={(val) => onChange({ value: val })}
            inputRef={inputRef}
            entryRef={entryRef}
            kept={kept}
          />
        )}

        {type === "text" && (
          <DebouncedTextInput
            ref={textFlushRef}
            inputRef={inputRef}
            value={value?.text || ""}
            onChange={(text) => onChange({ text })}
            placeholder={settings.placeholder || "Enter text..."}
            minLength={settings.min_length || undefined}
            maxLength={settings.max_length || undefined}
          />
        )}

        {type === "thumbs_up_down" && (
          <ThumbsInput value={value} onChange={onChange} focused={focused} />
        )}

        {fitProblem && (
          <Typography
            typography="s3"
            color={fitIsError ? "error.main" : "text.secondary"}
            role={fitIsError ? "alert" : undefined}
            data-testid="label-value-problem"
            sx={{ display: "block", mt: 0.5 }}
          >
            {fitProblem.text}
          </Typography>
        )}
      </Box>

      {label.allow_notes && (
        <Box sx={{ px: 1.5, pb: 1.5 }}>
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ mb: 0.5, display: "block" }}
          >
            Notes (optional)
          </Typography>
          <TextField
            fullWidth
            size="small"
            multiline
            minRows={2}
            maxRows={4}
            placeholder="Add notes for this label..."
            value={labelNotes || ""}
            onChange={(e) => onLabelNotesChange?.(e.target.value)}
          />
        </Box>
      )}
    </Box>
  );
}

Kbd.propTypes = {
  children: PropTypes.node,
};

LabelInput.propTypes = {
  label: PropTypes.object.isRequired,
  value: PropTypes.any,
  // The value the item was opened with (the stored answer), if any.
  loadedValue: PropTypes.any,
  onChange: PropTypes.func.isRequired,
  index: PropTypes.number,
  focused: PropTypes.bool,
  hasError: PropTypes.bool,
  textFlushRef: PropTypes.any,
  // KH B1: a numeric field's pending refusal (useEntryRefusals().refFor(id)).
  entryRef: PropTypes.any,
  labelNotes: PropTypes.string,
  onLabelNotesChange: PropTypes.func,
};

// ---------------------------------------------------------------------------
// Debounced text input — keeps local state and debounces parent onChange (300ms).
// Exposes flush() via ref so parent can synchronously push latest value before submit.
// ---------------------------------------------------------------------------
const DebouncedTextInput = forwardRef(function DebouncedTextInput(
  { inputRef, value, onChange, placeholder, minLength, maxLength },
  ref,
) {
  const [localValue, setLocalValue] = useState(value);
  const timerRef = useRef(null);
  const localRef = useRef(value);
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;

  // Sync from parent when value changes externally (e.g. annotation reload)
  useEffect(() => {
    setLocalValue(value);
    localRef.current = value;
  }, [value]);

  const handleChange = useCallback((e) => {
    const text = e.target.value;
    setLocalValue(text);
    localRef.current = text;
    clearTimeout(timerRef.current);
    timerRef.current = setTimeout(() => {
      timerRef.current = null;
      onChangeRef.current(text);
    }, 300);
  }, []);

  // Expose flush so parent can push latest value synchronously before submit
  useImperativeHandle(ref, () => ({
    flush() {
      if (timerRef.current) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
        onChangeRef.current(localRef.current);
      }
    },
  }));

  // Clear timer on unmount
  useEffect(() => () => clearTimeout(timerRef.current), []);

  return (
    <TextField
      inputRef={inputRef}
      multiline
      minRows={1}
      maxRows={4}
      fullWidth
      size="small"
      placeholder={placeholder}
      value={localValue}
      onChange={handleChange}
      inputProps={{ minLength, maxLength }}
      sx={{
        "& .MuiOutlinedInput-root": {
          bgcolor: "background.paper",
          fontSize: 11,
        },
      }}
    />
  );
});

DebouncedTextInput.propTypes = {
  inputRef: PropTypes.any,
  value: PropTypes.string,
  onChange: PropTypes.func.isRequired,
  placeholder: PropTypes.string,
  minLength: PropTypes.number,
  maxLength: PropTypes.number,
};

// ---------------------------------------------------------------------------
// Star rating with number key hints
// ---------------------------------------------------------------------------
function StarInput({ value, settings, onChange, focused }) {
  const max = settings.no_of_stars || 5;
  const current = value?.rating || 0;

  return (
    <Stack spacing={0.5}>
      <Stack direction="row" spacing={0.25} alignItems="center">
        {Array.from({ length: max }, (_, i) => {
          const starVal = i + 1;
          const isActive = starVal <= current;
          return (
            <ButtonBase
              component="div"
              key={starVal}
              onKeyDown={preventModifiedKeyActivation}
              onKeyUp={preventModifiedKeyActivation}
              onClick={handleOptionClick(() =>
                onChange({ rating: starVal === current ? 0 : starVal }),
              )}
              sx={{
                textAlign: "left",
                position: "relative",
                cursor: "pointer",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                width: 32,
                height: 32,
                borderRadius: "4px",
                transition: "all 0.12s",
                bgcolor: isActive ? "status.danger.bg" : "transparent",
                "&:hover": {
                  bgcolor: "status.danger.bg",
                },
              }}
            >
              <Iconify
                icon={isActive ? "solar:star-bold" : "solar:star-line-duotone"}
                width={18}
                sx={{
                  color: isActive ? "status.danger.fg" : "text.disabled",
                  transition: "color 0.12s",
                }}
              />
              {focused && (
                <Box
                  sx={{
                    position: "absolute",
                    bottom: -1,
                    fontSize: 10,
                    fontWeight: 600,
                    color: "text.disabled",
                    lineHeight: 1,
                  }}
                >
                  {starVal === 10 ? 0 : starVal}
                </Box>
              )}
            </ButtonBase>
          );
        })}
      </Stack>
      {focused && max >= 10 && (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.5,
            color: "text.secondary",
          }}
        >
          <Typography variant="caption" sx={{ fontSize: 11 }}>
            Press
          </Typography>
          <Kbd>0</Kbd>
          <Typography variant="caption" sx={{ fontSize: 11 }}>
            for 10
          </Typography>
        </Box>
      )}
    </Stack>
  );
}

StarInput.propTypes = {
  value: PropTypes.any,
  settings: PropTypes.object,
  onChange: PropTypes.func.isRequired,
  focused: PropTypes.bool,
};

// ---------------------------------------------------------------------------
// Thumbs up / down with shortcut hints
// ---------------------------------------------------------------------------
function ThumbsInput({ value, onChange, focused }) {
  const isUp = value?.value === "up";
  const isDown = value?.value === "down";

  return (
    <Stack direction="row" spacing={1}>
      <ButtonBase
        component="div"
        onKeyDown={preventModifiedKeyActivation}
        onKeyUp={preventModifiedKeyActivation}
        onClick={handleOptionClick(() =>
          onChange({ value: isUp ? null : "up" }),
        )}
        sx={{
          justifyContent: "flex-start",
          textAlign: "left",
          display: "flex",
          alignItems: "center",
          gap: 0.75,
          px: 1.5,
          py: 0.75,
          borderRadius: "4px",
          cursor: "pointer",
          border: "1px solid",
          borderColor: isUp ? "status.success.fg" : "divider",
          bgcolor: isUp ? "status.success.bg" : "transparent",
          transition: "all 0.15s",
          "&:hover": {
            borderColor: "status.success.fg",
            bgcolor: "status.success.bg",
          },
        }}
      >
        <Iconify
          icon="solar:like-bold"
          width={18}
          sx={{ color: isUp ? "status.success.fg" : "text.secondary" }}
        />
        <Typography
          variant="caption"
          fontWeight={500}
          color={isUp ? "status.success.fg" : "text.secondary"}
        >
          Yes
        </Typography>
        {focused && <Kbd>1</Kbd>}
      </ButtonBase>
      <ButtonBase
        component="div"
        onKeyDown={preventModifiedKeyActivation}
        onKeyUp={preventModifiedKeyActivation}
        onClick={handleOptionClick(() =>
          onChange({ value: isDown ? null : "down" }),
        )}
        sx={{
          justifyContent: "flex-start",
          textAlign: "left",
          display: "flex",
          alignItems: "center",
          gap: 0.75,
          px: 1.5,
          py: 0.75,
          borderRadius: "4px",
          cursor: "pointer",
          border: "1px solid",
          borderColor: isDown ? "status.danger.fg" : "divider",
          bgcolor: isDown ? "status.danger.bg" : "transparent",
          transition: "all 0.15s",
          "&:hover": {
            borderColor: "status.danger.fg",
            bgcolor: "status.danger.bg",
          },
        }}
      >
        <Iconify
          icon="solar:dislike-bold"
          width={18}
          sx={{ color: isDown ? "status.danger.fg" : "text.secondary" }}
        />
        <Typography
          variant="caption"
          fontWeight={500}
          color={isDown ? "status.danger.fg" : "text.secondary"}
        >
          No
        </Typography>
        {focused && <Kbd>2</Kbd>}
      </ButtonBase>
    </Stack>
  );
}

ThumbsInput.propTypes = {
  value: PropTypes.any,
  onChange: PropTypes.func.isRequired,
  focused: PropTypes.bool,
};

// ---------------------------------------------------------------------------
// Categorical
// ---------------------------------------------------------------------------
function getOptionLabel(opt) {
  if (typeof opt === "string") return opt;
  return opt?.label || opt?.value || "";
}

function CategoricalInput({ settings, value, onChange, focused }) {
  const rawOptions = settings.options || [];
  const options = rawOptions.map(getOptionLabel).filter(Boolean);
  const isMulti = settings.multi_choice || false;

  const keyHintFor = (i) => {
    if (options.length > 10) return null;
    if (i < 9) return i + 1;
    if (i === 9 && options.length === 10) return 0;
    return null;
  };

  if (isMulti) {
    return (
      <Stack spacing={0.25}>
        {options.map((opt, i) => (
          <ButtonBase
            component="div"
            key={opt}
            onKeyDown={preventModifiedKeyActivation}
            onKeyUp={preventModifiedKeyActivation}
            onClick={handleOptionClick(() => {
              const next = value.includes(opt)
                ? value.filter((v) => v !== opt)
                : [...value, opt];
              onChange(next);
            })}
            sx={{
              textAlign: "left",
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 1,
              px: 0,
              py: 0.5,
              borderRadius: "4px",
              cursor: "pointer",
              bgcolor: value.includes(opt)
                ? "status.success.bg"
                : "transparent",
              "&:hover": { bgcolor: "action.hover" },
              transition: "background-color 0.12s",
            }}
          >
            <Box
              sx={{ display: "flex", alignItems: "center", gap: 0.75, flex: 1 }}
            >
              <Checkbox
                checked={value.includes(opt)}
                size="small"
                sx={{
                  p: 0,
                  color: "text.disabled",
                  "&.Mui-checked": { color: "status.success.fg" },
                }}
              />
              <Typography variant="body2">{opt}</Typography>
            </Box>
            {focused && keyHintFor(i) !== null && <Kbd>{keyHintFor(i)}</Kbd>}
          </ButtonBase>
        ))}
      </Stack>
    );
  }

  return (
    <Stack spacing={0.25}>
      {options.map((opt, i) => {
        const isSelected = value[0] === opt;
        return (
          <ButtonBase
            component="div"
            key={opt}
            onKeyDown={preventModifiedKeyActivation}
            onKeyUp={preventModifiedKeyActivation}
            // Clicking an already-selected option deselects it (sends empty array) — intentional
            onClick={handleOptionClick(() => onChange(isSelected ? [] : [opt]))}
            sx={{
              textAlign: "left",
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 1,
              px: 0.3,
              py: 0.5,
              borderRadius: "4px",
              cursor: "pointer",
              bgcolor: isSelected ? "status.success.bg" : "transparent",
              "&:hover": { bgcolor: "action.hover" },
              transition: "background-color 0.12s",
            }}
          >
            <Box
              sx={{ display: "flex", alignItems: "center", gap: 0.75, flex: 1 }}
            >
              <Radio
                checked={isSelected}
                size="small"
                sx={{
                  p: 0,
                  color: "text.disabled",
                  "&.Mui-checked": { color: "status.success.fg" },
                }}
              />
              <Typography variant="body2">{opt}</Typography>
            </Box>
            {focused && keyHintFor(i) !== null && <Kbd>{keyHintFor(i)}</Kbd>}
          </ButtonBase>
        );
      })}
    </Stack>
  );
}

CategoricalInput.propTypes = {
  settings: PropTypes.object,
  value: PropTypes.array.isRequired,
  onChange: PropTypes.func.isRequired,
  focused: PropTypes.bool,
};

// ---------------------------------------------------------------------------
// Numeric
// ---------------------------------------------------------------------------
function NumericInput({
  name,
  settings,
  value,
  onChange,
  inputRef,
  entryRef,
  kept,
}) {
  const min = settings.min ?? 0;
  const max = settings.max ?? 10;
  const rawStep = settings.step_size ?? settings.step ?? 1;
  const step = Number(rawStep) > 0 ? Number(rawStep) : 1;
  const displayType = settings.display_type || "slider";

  // KH B1: a typed number reaches the score only when it fits the rule;
  // the rule and any refusal show under the field (no silent clamp).
  const entry = useNumberDraft({
    name,
    settings,
    value,
    onChange,
    entryRef,
    kept,
  });

  if (displayType === "button") {
    const buttonValues = [];
    for (
      let option = Number(min);
      option <= Number(max) + Number.EPSILON && buttonValues.length < 101;
      option += step
    ) {
      buttonValues.push(Number(option.toFixed(6)));
    }
    if (!buttonValues.includes(Number(max))) buttonValues.push(Number(max));

    return (
      <Stack spacing={1}>
        <Stack direction="row" flexWrap="wrap" gap={0.75}>
          {buttonValues.map((option) => {
            const selected = Number(value) === Number(option);
            return (
              <Button
                key={option}
                size="small"
                variant={selected ? "contained" : "outlined"}
                color="primary"
                onKeyDown={preventModifiedKeyActivation}
                onKeyUp={preventModifiedKeyActivation}
                onClick={handleOptionClick(() => onChange(option))}
                sx={{
                  minWidth: 42,
                }}
              >
                {option}
              </Button>
            );
          })}
        </Stack>
        <TextField
          inputRef={inputRef}
          type="number"
          size="small"
          value={entry.text}
          onChange={entry.onChange}
          onBlur={entry.onBlur}
          error={Boolean(entry.error)}
          inputProps={{ min, max, step, "aria-label": name }}
          sx={{
            width: 96,
            "& .MuiOutlinedInput-root": { fontSize: 11, color: "text.primary" },
            "& input": { textAlign: "center", px: 0.5 },
          }}
        />
        <NumberRule entry={entry} />
      </Stack>
    );
  }

  // HO S5: an unscored label is not a score at the
  // minimum: no thumb, no filled track, read as `Not scored`. Its value sits
  // one step below the rail, so a click anywhere on the rail (the minimum
  // too) is a change and sets the stepped value; the thumb then shows.
  const unscored = value == null;
  return (
    <Stack spacing={0.5}>
      <Stack direction="row" spacing={2} alignItems="center">
        <Slider
          value={unscored ? min - step : value}
          min={min}
          max={max}
          step={step}
          onChange={(_, v) => onChange(v)}
          getAriaValueText={unscored ? () => "Not scored" : undefined}
          data-unscored={unscored ? "true" : undefined}
          sx={{
            flex: 1,
            color: "status.info.fg",
            ...(unscored && {
              "& .MuiSlider-track": { display: "none" },
              "& .MuiSlider-thumb:not(.Mui-focusVisible)": { opacity: 0 },
            }),
          }}
        />
        <TextField
          inputRef={inputRef}
          type="number"
          size="small"
          value={entry.text}
          onChange={entry.onChange}
          onBlur={entry.onBlur}
          error={Boolean(entry.error)}
          inputProps={{ min, max, step, "aria-label": name }}
          sx={{
            width: 64,
            "& .MuiOutlinedInput-root": { fontSize: 11, color: "text.primary" },
            "& input": { textAlign: "center", px: 0.5 },
          }}
        />
      </Stack>
      <NumberRule entry={entry} />
    </Stack>
  );
}

NumericInput.propTypes = {
  name: PropTypes.string,
  settings: PropTypes.object,
  value: PropTypes.number,
  onChange: PropTypes.func.isRequired,
  inputRef: PropTypes.any,
  entryRef: PropTypes.any,
  kept: PropTypes.bool,
};
