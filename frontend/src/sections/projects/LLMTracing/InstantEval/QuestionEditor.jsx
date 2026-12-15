import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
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
            value={definitions?.[category] || ""}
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
              <Iconify icon="solar:close-linear" width={16} />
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
}) {
  const answerLabelId = useId();
  const update = (patch) => onChange({ ...value, ...patch });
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
          <Tooltip title="Remove question">
            <IconButton
              size="small"
              onClick={onRemove}
              aria-label={`Remove question ${index + 1}`}
            >
              <Iconify icon="solar:close-linear" width={16} />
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
          onChange={(_, answerType) => answerType && update({ answerType })}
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
          <CategoryEditor
            categories={value.categories || []}
            definitions={value.definitions || {}}
            onChange={update}
            maxCategories={maxCategories}
          />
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
};
