import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  PropertyPicker,
  useTraceFilterProperties,
} from "src/sections/projects/LLMTracing/TraceFilterPanel";
import { cutMiddle, measureLabel, measureWord } from "../api/splitApi";
import { useLiveRead } from "./liveApi";
import {
  recordedAttributeKeys,
  splitPickerProperties,
  splitSuggestionOption,
  splitTriggerTip,
  suggestionProperty,
  topicAttributeProperties,
} from "./splitPicker";

// Long dotted keys keep both ends: "gen_ai…time_to_first_token".
const TRIGGER_CUT = 28;
const ROW_CUT = 34;

/**
 * Split by: the filter's property picker in split mode. A pinned None
 * clears the split; unsearched, the properties that explain most lead
 * (Suggested, with their biggest gap); the catalog follows by category; the
 * properties a split can't use wait greyed behind "Show N more", each with
 * its reason.
 *
 * `prefix` names the control ("Split by"); the topic page's group cards
 * pass none and name only the attribute, with no None and no clear.
 */
export default function LiveSplit({
  scope,
  value,
  onSelect,
  prefix = "Split by",
  clearable = true,
  allowNone = true,
  caption,
}) {
  const [anchor, setAnchor] = useState(null);
  const open = Boolean(anchor);
  const { project_id, lens, start, end, filters, measure } = scope;
  const suggestions = useLiveRead(
    "suggestions",
    { project_id, lens, start, end, filters, measure },
    open,
  );
  const fields = useTraceFilterProperties(project_id, {
    enabled: open,
    sourceScope: "spans",
  });
  const close = () => setAnchor(null);
  const pick = (next) => {
    close();
    onSelect(next);
  };
  // The catalog's properties, and the attributes the topics' own units hold
  // that it doesn't list (a project whose catalog has none still lists its
  // attributes). The picker is the hub's (`designed`): each System field is
  // listed once, though the catalog and the server's split keys both name
  // it.
  // An attribute the topics hold no values for can't split ("No values
  // recorded"), once the server has listed every key they hold.
  const { usable, unavailable, eligible, toSplit } = splitPickerProperties(
    [
      ...(fields.data ?? []),
      ...topicAttributeProperties(suggestions.data, fields.data),
    ],
    recordedAttributeKeys(suggestions),
  );
  const suggested = suggestions.isError
    ? []
    : (suggestions.data?.suggested ?? []).slice(0, 3);
  const word = measureWord(measureLabel(measure));
  const label = value?.label || value?.key || "None";
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.5}
      sx={{ maxWidth: "100%" }}
    >
      <ButtonBase
        aria-label={`${prefix || "Attribute"}: ${label}`}
        aria-haspopup="listbox"
        aria-expanded={open}
        title={value ? splitTriggerTip(value) : undefined}
        onClick={(e) => setAnchor(e.currentTarget)}
        sx={{
          minHeight: 28,
          maxWidth: "100%",
          gap: 0.75,
          px: 1,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "6px",
          typography: "s1",
          "&:hover": { bgcolor: "action.hover" },
          "&.Mui-focusVisible": {
            outline: "2px solid",
            outlineColor: "border.focus",
          },
        }}
      >
        {prefix && (
          <Box
            component="span"
            color="text.secondary"
            sx={{ whiteSpace: "nowrap" }}
          >
            {prefix}
          </Box>
        )}
        <Typography
          variant="s1"
          component="span"
          noWrap
          sx={{ fontWeight: 500 }}
        >
          {cutMiddle(label, TRIGGER_CUT)}
        </Typography>
        <Iconify icon="solar:alt-arrow-down-linear" width={11} />
      </ButtonBase>
      {value && clearable && (
        <IconButton
          size="small"
          aria-label="Clear split"
          onClick={() => pick(null)}
        >
          <Iconify width={13} icon="solar:close-linear" />
        </IconButton>
      )}
      {open && (
        <PropertyPicker
          projectId={project_id}
          anchorEl={anchor}
          open
          onClose={close}
          source="spans"
          pickerSource="spans"
          properties={usable}
          unifiedCatalogActive={fields.usesUnifiedCatalog}
          catalogLoading={fields.isLoading}
          catalogError={fields.isError}
          hasNextCatalogPage={fields.hasNextPage}
          isFetchingNextCatalogPage={fields.isFetchingNextPage}
          catalogNextPageError={fields.isFetchNextPageError}
          loadNextCatalogPage={fields.fetchNextPage}
          catalogContinuationKey={fields.continuationKey}
          catalogQueryProvenance={fields.queryProvenance}
          catalogCategoryCounts={fields.categoryCounts}
          catalogCategoryCountsExact={fields.categoryCountsExact}
          propertyFilter={eligible}
          designed
          splitMode={{
            caption,
            selectedId: value?.key ?? null,
            // The topic page's group cards always show an attribute.
            onNone: allowNone ? () => pick(null) : undefined,
            suggestions: suggested.map((item, index) =>
              splitSuggestionOption(
                item,
                index,
                () => pick(suggestionProperty(item, usable)),
                usable,
              ),
            ),
            suggestionsTip: `Biggest ${word} gap when split by this`,
            unavailable,
            formatName: (name) => cutMiddle(name, ROW_CUT),
          }}
          onSelect={(property) => {
            const next = toSplit(property);
            if (next) pick(next);
          }}
        />
      )}
    </Stack>
  );
}
LiveSplit.propTypes = {
  scope: PropTypes.object.isRequired,
  value: PropTypes.object,
  onSelect: PropTypes.func.isRequired,
  prefix: PropTypes.string,
  clearable: PropTypes.bool,
  allowNone: PropTypes.bool,
  // The menu's top lines: what the split affects and what it does not.
  caption: PropTypes.arrayOf(PropTypes.string),
};
