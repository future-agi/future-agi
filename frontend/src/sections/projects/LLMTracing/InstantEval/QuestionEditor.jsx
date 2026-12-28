import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Chip,
  IconButton,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  ANSWER_TYPES,
  MAX_CATEGORIES,
  MAX_DEFINITION_LENGTH,
  MAX_QUESTION_LENGTH,
  readDefinition,
} from "./instantEvalPayloads";

// Each category can carry a definition: Jev's rule for when to pick it.
function CategoryEditor({
  categories,
  definitions,
  onChange,
  maxCategories = MAX_CATEGORIES,
}) {
  const [draft, setDraft] = useState("");
  const add = () => {
    const value = draft.trim();
    if (!value || categories.length >= maxCategories) return;
    if (categories.some((c) => c.toLowerCase() === value.toLowerCase())) {
      setDraft("");
      return;
    }
    onChange({ categories: [...categories, value], definitions });
    setDraft("");
  };
  const remove = (index) => {
    const label = categories[index];
    const rest = { ...definitions };
    delete rest[label];
    onChange({
      categories: categories.filter((_, i) => i !== index),
      definitions: rest,
    });
  };
  return (
    <Stack spacing={0.75}>
      {categories.map((category, index) => (
        <Stack
          key={`${category}-${index}`}
          direction="row"
          alignItems="center"
          spacing={1}
        >
          <Typography
            variant="body2"
            noWrap
            title={category}
            sx={{ width: 120, flexShrink: 0 }}
          >
            {category}
          </Typography>
          <TextField
            size="small"
            fullWidth
            value={readDefinition(definitions, category)}
            placeholder="When should Jev pick this? (optional)"
            onChange={(event) =>
              onChange({
                categories,
                definitions: { ...definitions, [category]: event.target.value },
              })
            }
            inputProps={{
              maxLength: MAX_DEFINITION_LENGTH,
              "aria-label": `Definition of ${category}`,
            }}
            sx={{ "& .MuiInputBase-input": { py: 0.5 } }}
          />
          <Tooltip title={`Remove ${category}`}>
            <IconButton
              size="small"
              onClick={() => remove(index)}
              aria-label={`Remove ${category}`}
            >
              <Iconify icon="solar:close-linear" width={14} />
            </IconButton>
          </Tooltip>
        </Stack>
      ))}
      <TextField
        size="small"
        fullWidth
        placeholder={
          categories.length >= maxCategories
            ? `Up to ${maxCategories} categories`
            : "Type a category and press Enter"
        }
        value={draft}
        disabled={categories.length >= maxCategories}
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter" || event.key === ",") {
            event.preventDefault();
            add();
          }
        }}
        onBlur={add}
        inputProps={{ "aria-label": "Add category", maxLength: 200 }}
      />
    </Stack>
  );
}

CategoryEditor.propTypes = {
  categories: PropTypes.arrayOf(PropTypes.string).isRequired,
  definitions: PropTypes.object,
  onChange: PropTypes.func.isRequired,
  maxCategories: PropTypes.number,
};

// Inside the Insights hub the labels are deletable chips with an "Add a
// label, then Enter" box after them, and an ⓘ that says how they are used.
function CategoryChips({
  categories,
  definitions,
  onChange,
  maxCategories = MAX_CATEGORIES,
  noun,
}) {
  const [draft, setDraft] = useState("");
  const add = () => {
    const value = draft.trim();
    if (!value || categories.length >= maxCategories) return;
    setDraft("");
    if (categories.some((c) => c.toLowerCase() === value.toLowerCase())) return;
    onChange({ categories: [...categories, value], definitions });
  };
  const remove = (label) => {
    const rest = { ...definitions };
    delete rest[label];
    onChange({
      categories: categories.filter((c) => c !== label),
      definitions: rest,
    });
  };
  return (
    <Stack
      direction="row"
      spacing={0.75}
      useFlexGap
      flexWrap="wrap"
      alignItems="center"
      role="group"
      aria-label="Labels"
    >
      {categories.map((label) => (
        <Chip
          key={label}
          size="small"
          variant="outlined"
          label={label}
          title={readDefinition(definitions, label) || label}
          onDelete={() => remove(label)}
          // The chip's ×, a button named for its label, as the design
          // draws it.
          deleteIcon={
            <Box
              component="span"
              role="button"
              aria-label={`Remove ${label}`}
              sx={{ display: "inline-flex" }}
            >
              <Iconify icon="solar:close-linear" width={11} />
            </Box>
          }
          sx={{ "& .MuiChip-deleteIcon": { ml: 0.25 } }}
        />
      ))}
      {categories.length < maxCategories && (
        <TextField
          size="small"
          placeholder="Add a label, then Enter"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" || event.key === ",") {
              event.preventDefault();
              add();
            }
          }}
          onBlur={add}
          inputProps={{ "aria-label": "Add a label", maxLength: 200 }}
          sx={{ width: 200, "& .MuiInputBase-input": { py: 0.25 } }}
        />
      )}
      <Tooltip
        arrow
        describeChild
        title={`Up to ${maxCategories} labels. Each ${noun} gets exactly one. Jev can say it is unsure.`}
      >
        <Box
          component="span"
          tabIndex={0}
          aria-label="How labels are used"
          sx={{
            display: "inline-flex",
            color: "text.disabled",
            cursor: "help",
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "border.focus",
            },
          }}
        >
          <Iconify icon="solar:info-circle-linear" width={13} />
        </Box>
      </Tooltip>
    </Stack>
  );
}

CategoryChips.propTypes = {
  categories: PropTypes.arrayOf(PropTypes.string).isRequired,
  definitions: PropTypes.object,
  onChange: PropTypes.func.isRequired,
  maxCategories: PropTypes.number,
  noun: PropTypes.string,
};

// A toggle shows no keyboard focus of its own: ring it like the size cards.
const answerTypeSx = {
  px: 1.5,
  py: 0.25,
  "&:focus-visible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: 1,
  },
};

const BARE_INPUT_SX = { "& .MuiInputBase-root": { px: 1.5, py: 1 } };

export default function QuestionEditor({
  index,
  value,
  error,
  onChange,
  onRemove,
  autoFocus,
  placeholder,
  // A surface that holds questions to fewer categories than Jev takes (the
  // simulation run page: 8). Observe leaves it at the default.
  maxCategories = MAX_CATEGORIES,
  // Inside a panel of its own (the Insights hub's composer): no border or
  // padding here.
  bare = false,
  // Words before the answer type ("Answer as"), which then name it.
  answerLabel,
  // The heading, when not "Question N".
  label,
  // Labels as chips (the hub), and the labels Categories starts with when
  // it is picked with none yet.
  chips = false,
  presetLabels,
  // What each answered row is called in the labels' ⓘ ("session").
  noun = "row",
}) {
  const answerLabelId = useId();
  const update = (patch) => onChange({ ...value, ...patch });
  // Filled only when turned to Categories, so deleting every label leaves
  // the list empty.
  const pickType = (answerType) => {
    if (!answerType) return;
    const fill =
      answerType === ANSWER_TYPES.CATEGORY &&
      !(value.categories || []).length &&
      presetLabels?.length;
    update(
      fill
        ? { answerType, categories: presetLabels.slice(0, maxCategories) }
        : { answerType },
    );
  };
  return (
    <Box
      sx={
        bare
          ? undefined
          : {
              border: "1px solid",
              borderColor: error ? "status.danger.solid" : "divider",
              borderRadius: "8px",
              p: 1.5,
            }
      }
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        sx={{ mb: 1 }}
      >
        <Typography variant="caption" color="text.secondary" fontWeight={600}>
          {label || `Question ${index + 1}`}
        </Typography>
        {onRemove && (
          <Tooltip title={bare ? "Remove this question" : "Remove question"}>
            <IconButton
              size="small"
              onClick={onRemove}
              aria-label={`Remove question ${index + 1}`}
            >
              {/* The hub's panel removes with a trash can, as the design. */}
              <Iconify
                icon={
                  bare ? "solar:trash-bin-trash-linear" : "solar:close-linear"
                }
                width={bare ? 14 : 16}
              />
            </IconButton>
          </Tooltip>
        )}
      </Stack>
      <TextField
        multiline
        minRows={2}
        fullWidth
        autoFocus={autoFocus}
        value={value.question}
        onChange={(event) => update({ question: event.target.value })}
        placeholder={
          placeholder ||
          "Did the agent promise a refund without checking the order first?"
        }
        error={Boolean(error)}
        helperText={error || " "}
        inputProps={{
          maxLength: MAX_QUESTION_LENGTH,
          "aria-label": `Question ${index + 1}`,
        }}
        // In the hub's panel the box keeps the inputs' own inner padding,
        // so the text and its placeholder never sit on the border.
        sx={bare ? BARE_INPUT_SX : undefined}
      />
      <Stack direction="row" alignItems="center" spacing={1.5}>
        {answerLabel && (
          <Typography
            id={answerLabelId}
            variant="s1"
            color="text.secondary"
            component="span"
          >
            {answerLabel}
          </Typography>
        )}
        <ToggleButtonGroup
          exclusive
          size="small"
          value={value.answerType}
          onChange={(_, answerType) => pickType(answerType)}
          aria-label={
            answerLabel ? undefined : `Answer type for question ${index + 1}`
          }
          aria-labelledby={answerLabel ? answerLabelId : undefined}
        >
          <ToggleButton value={ANSWER_TYPES.YES_NO} sx={answerTypeSx}>
            Yes / No
          </ToggleButton>
          <ToggleButton value={ANSWER_TYPES.CATEGORY} sx={answerTypeSx}>
            Categories
          </ToggleButton>
        </ToggleButtonGroup>
      </Stack>
      {value.answerType === ANSWER_TYPES.CATEGORY && (
        <Box sx={{ mt: 1.25 }}>
          {chips ? (
            <CategoryChips
              categories={value.categories || []}
              definitions={value.definitions || {}}
              onChange={update}
              maxCategories={maxCategories}
              noun={noun}
            />
          ) : (
            <CategoryEditor
              categories={value.categories || []}
              definitions={value.definitions || {}}
              onChange={update}
              maxCategories={maxCategories}
            />
          )}
        </Box>
      )}
    </Box>
  );
}

QuestionEditor.propTypes = {
  index: PropTypes.number.isRequired,
  value: PropTypes.shape({
    question: PropTypes.string,
    answerType: PropTypes.string,
    categories: PropTypes.arrayOf(PropTypes.string),
    definitions: PropTypes.object,
  }).isRequired,
  error: PropTypes.string,
  onChange: PropTypes.func.isRequired,
  onRemove: PropTypes.func,
  autoFocus: PropTypes.bool,
  placeholder: PropTypes.string,
  maxCategories: PropTypes.number,
  bare: PropTypes.bool,
  answerLabel: PropTypes.string,
  label: PropTypes.string,
  chips: PropTypes.bool,
  presetLabels: PropTypes.arrayOf(PropTypes.string),
  noun: PropTypes.string,
};
