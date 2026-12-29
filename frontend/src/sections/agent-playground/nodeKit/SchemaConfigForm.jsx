// Schema-driven config form: renders `config_schema` + `ui_schema` inside the
// drawer's react-hook-form (values under `name`, default "config"). Server
// strings are shown as text only.
import React, { useCallback } from "react";
import PropTypes from "prop-types";
import { Box, Button, IconButton, Stack, Typography } from "@mui/material";
import { useController, useFormContext, useWatch } from "react-hook-form";
import get from "lodash/get";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { emptyFor } from "src/sections/common/ValueViewer/SchemaForm";
import { resolveWidget } from "./widgets";
import { resolveActions } from "./actions";
import "./extensions";
import {
  actionsOf,
  fieldText,
  fixedFooterOf,
  isInline,
  isVisible,
  itemTitle,
  optionsOf,
  orderedKeys,
  uiOf,
} from "./schemaUi";

const errorAt = (errors, name) => {
  const e = get(errors, name);
  return typeof e?.message === "string" ? e.message : undefined;
};

/** A new list item: the item schema's default, else an empty value. */
const newItemFor = (itemSchema) => {
  if (itemSchema && "default" in itemSchema) return itemSchema.default;
  const empty = emptyFor(itemSchema);
  if (empty && typeof empty === "object" && !Array.isArray(empty)) {
    const props = itemSchema?.properties ?? {};
    return Object.fromEntries(
      Object.entries(props)
        .filter(([, s]) => s && "default" in s)
        .map(([k, s]) => [k, s.default]),
    );
  }
  return empty;
};

function FieldActions({ ui, name, schema, nodeId, disabled }) {
  const { getValues, setValue } = useFormContext();
  const actions = resolveActions(actionsOf(ui));
  if (!actions.length) return null;
  return (
    <Stack direction="row" spacing={1} justifyContent="flex-end">
      {actions.map(({ name: actionName, Component }) => (
        <Component
          key={actionName}
          value={getValues(name)}
          onChange={(next) =>
            setValue(name, next, { shouldDirty: true, shouldTouch: true })
          }
          schema={schema}
          path={name}
          nodeId={nodeId}
          disabled={disabled}
          getValues={getValues}
        />
      ))}
    </Stack>
  );
}

FieldActions.propTypes = {
  ui: PropTypes.object,
  name: PropTypes.string.isRequired,
  schema: PropTypes.object,
  nodeId: PropTypes.string,
  disabled: PropTypes.bool,
};

function LeafField({
  name,
  schema,
  ui,
  Component,
  text,
  required,
  disabled,
  nodeId,
}) {
  const { control } = useFormContext();
  const { field, fieldState } = useController({ name, control });
  const error = fieldState.error?.message;
  return (
    <Component
      value={field.value}
      onChange={field.onChange}
      schema={schema}
      options={optionsOf(ui)}
      path={name}
      nodeId={nodeId}
      disabled={disabled}
      error={typeof error === "string" ? error : undefined}
      errors={typeof error === "string" ? [error] : []}
      label={text.label}
      help={text.help}
      placeholder={text.placeholder}
      required={required}
    />
  );
}

LeafField.propTypes = {
  name: PropTypes.string.isRequired,
  schema: PropTypes.object,
  ui: PropTypes.object,
  Component: PropTypes.elementType.isRequired,
  text: PropTypes.object.isRequired,
  required: PropTypes.bool,
  disabled: PropTypes.bool,
  nodeId: PropTypes.string,
};

function SchemaField({
  name,
  schema,
  ui,
  fieldKey,
  required,
  disabled,
  nodeId,
}) {
  const { getValues } = useFormContext();
  if (ui?.["ui:hidden"] === true) return null;
  const isDisabled =
    disabled || ui?.["ui:readOnly"] === true || schema?.readOnly === true;
  const text = fieldText(schema, ui, fieldKey);
  const widget = resolveWidget(ui?.["ui:widget"], schema, getValues(name));

  let body;
  if (widget.name === "group") {
    body = (
      <GroupField
        name={name}
        schema={schema}
        ui={ui}
        label={text.label}
        help={text.help}
        disabled={isDisabled}
        nodeId={nodeId}
      />
    );
  } else if (widget.name === "list") {
    body = (
      <ListField
        name={name}
        schema={schema}
        ui={ui}
        label={text.label}
        help={text.help}
        disabled={isDisabled}
        nodeId={nodeId}
      />
    );
  } else {
    body = (
      <LeafField
        name={name}
        schema={schema}
        ui={ui}
        Component={widget.Component}
        text={text}
        required={required}
        disabled={isDisabled}
        nodeId={nodeId}
      />
    );
  }
  return (
    <Stack spacing={0.5} sx={{ flex: 1, minWidth: 0 }} data-field={name}>
      {body}
      <FieldActions
        ui={ui}
        name={name}
        schema={schema}
        nodeId={nodeId}
        disabled={isDisabled}
      />
    </Stack>
  );
}

SchemaField.propTypes = {
  name: PropTypes.string.isRequired,
  schema: PropTypes.object,
  ui: PropTypes.object,
  fieldKey: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  required: PropTypes.bool,
  disabled: PropTypes.bool,
  nodeId: PropTypes.string,
};

/** The properties of one object, in `ui:order`, honouring `ui:visibleIf`. */
function ObjectFields({ name, schema, ui, disabled, nodeId }) {
  const { control } = useFormContext();
  const values = useWatch({ control, name });
  const properties = schema?.properties ?? {};
  const required = new Set(
    Array.isArray(schema?.required) ? schema.required : [],
  );
  const keys = orderedKeys(properties, ui).filter((key) =>
    isVisible(uiOf(ui, key)["ui:visibleIf"], values),
  );
  return (
    <Stack
      direction={isInline(ui) ? "row" : "column"}
      spacing={isInline(ui) ? 1 : 1.5}
      alignItems={isInline(ui) ? "flex-start" : "stretch"}
    >
      {keys.map((key) => (
        <SchemaField
          key={key}
          name={`${name}.${key}`}
          fieldKey={key}
          schema={properties[key]}
          ui={uiOf(ui, key)}
          required={required.has(key)}
          disabled={disabled}
          nodeId={nodeId}
        />
      ))}
    </Stack>
  );
}

ObjectFields.propTypes = {
  name: PropTypes.string.isRequired,
  schema: PropTypes.object,
  ui: PropTypes.object,
  disabled: PropTypes.bool,
  nodeId: PropTypes.string,
};

function FieldHeading({ label, help, error }) {
  return (
    <Stack spacing={0.25}>
      {label && (
        <Typography typography="m3" color="text.primary">
          {label}
        </Typography>
      )}
      {help && (
        <Typography typography="s3" color="text.secondary">
          {help}
        </Typography>
      )}
      {error && (
        <Typography typography="s3" color="error.main" role="alert">
          {error}
        </Typography>
      )}
    </Stack>
  );
}

FieldHeading.propTypes = {
  label: PropTypes.string,
  help: PropTypes.string,
  error: PropTypes.string,
};

function GroupField({ name, schema, ui, label, help, disabled, nodeId }) {
  const {
    formState: { errors },
  } = useFormContext();
  return (
    <Stack
      spacing={1}
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        p: 1.5,
      }}
    >
      <FieldHeading label={label} help={help} error={errorAt(errors, name)} />
      <ObjectFields
        name={name}
        schema={schema}
        ui={ui}
        disabled={disabled}
        nodeId={nodeId}
      />
    </Stack>
  );
}

GroupField.propTypes = {
  name: PropTypes.string.isRequired,
  schema: PropTypes.object,
  ui: PropTypes.object,
  label: PropTypes.string,
  help: PropTypes.string,
  disabled: PropTypes.bool,
  nodeId: PropTypes.string,
};

function ListField({ name, schema, ui, label, help, disabled, nodeId }) {
  const {
    control,
    setValue,
    formState: { errors },
  } = useFormContext();
  const watched = useWatch({ control, name });
  const items = Array.isArray(watched) ? watched : [];
  const itemSchema = schema?.items ?? {};
  const itemUi = uiOf(ui, "items");
  const maxItems =
    typeof schema?.maxItems === "number" ? schema.maxItems : Infinity;
  const footer = fixedFooterOf(ui);

  const update = useCallback(
    (next) => setValue(name, next, { shouldDirty: true, shouldTouch: true }),
    [name, setValue],
  );
  const move = (from, to) => {
    if (to < 0 || to >= items.length) return;
    const next = [...items];
    const [item] = next.splice(from, 1);
    next.splice(to, 0, item);
    update(next);
  };

  return (
    <Stack spacing={1}>
      <FieldHeading label={label} help={help} error={errorAt(errors, name)} />
      {items.map((item, index) => {
        const title = itemTitle(
          ui?.["ui:itemTitle"],
          item,
          index,
          `Item ${index + 1}`,
        );
        const itemName = `${name}.${index}`;
        return (
          <Stack
            // Values live in the form state, so index keys are safe here.
            // eslint-disable-next-line react/no-array-index-key
            key={index}
            spacing={1}
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              p: 1.5,
            }}
          >
            <Stack direction="row" alignItems="center" spacing={0.5}>
              <Typography
                typography="s1"
                fontWeight="fontWeightMedium"
                color="text.primary"
                noWrap
                sx={{ flex: 1, minWidth: 0 }}
              >
                {title || `Item ${index + 1}`}
              </Typography>
              {!disabled && (
                <>
                  <CustomTooltip show title="Move up" size="small" arrow>
                    <span>
                      <IconButton
                        size="small"
                        aria-label={`Move ${title || `item ${index + 1}`} up`}
                        disabled={index === 0}
                        onClick={() => move(index, index - 1)}
                      >
                        <Iconify icon="solar:arrow-up-linear" width={16} />
                      </IconButton>
                    </span>
                  </CustomTooltip>
                  <CustomTooltip show title="Move down" size="small" arrow>
                    <span>
                      <IconButton
                        size="small"
                        aria-label={`Move ${title || `item ${index + 1}`} down`}
                        disabled={index === items.length - 1}
                        onClick={() => move(index, index + 1)}
                      >
                        <Iconify icon="solar:arrow-down-linear" width={16} />
                      </IconButton>
                    </span>
                  </CustomTooltip>
                  <CustomTooltip show title="Remove" size="small" arrow>
                    <IconButton
                      size="small"
                      aria-label={`Remove ${title || `item ${index + 1}`}`}
                      onClick={() =>
                        update(items.filter((_, i) => i !== index))
                      }
                    >
                      <Iconify
                        icon="solar:trash-bin-minimalistic-linear"
                        width={16}
                      />
                    </IconButton>
                  </CustomTooltip>
                </>
              )}
            </Stack>
            {itemSchema?.properties ? (
              <ObjectFields
                name={itemName}
                schema={itemSchema}
                ui={itemUi}
                disabled={disabled}
                nodeId={nodeId}
              />
            ) : (
              <SchemaField
                name={itemName}
                fieldKey=""
                schema={itemSchema}
                ui={itemUi}
                disabled={disabled}
                nodeId={nodeId}
              />
            )}
          </Stack>
        );
      })}
      {footer && (
        <Stack
          spacing={0.25}
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            p: 1.5,
            bgcolor: "action.hover",
          }}
        >
          <Typography typography="s1" fontWeight="fontWeightMedium">
            {footer.title}
          </Typography>
          {footer.help && (
            <Typography typography="s3" color="text.secondary">
              {footer.help}
            </Typography>
          )}
        </Stack>
      )}
      {!disabled && (
        <Box>
          <Button
            size="small"
            variant="outlined"
            startIcon={<Iconify icon="solar:add-circle-linear" width={16} />}
            disabled={items.length >= maxItems}
            onClick={() => update([...items, newItemFor(itemSchema)])}
          >
            {typeof ui?.["ui:addLabel"] === "string" && ui["ui:addLabel"]
              ? ui["ui:addLabel"]
              : "Add item"}
          </Button>
        </Box>
      )}
    </Stack>
  );
}

ListField.propTypes = {
  name: PropTypes.string.isRequired,
  schema: PropTypes.object,
  ui: PropTypes.object,
  label: PropTypes.string,
  help: PropTypes.string,
  disabled: PropTypes.bool,
  nodeId: PropTypes.string,
};

/**
 * The config form of a generic node.
 * @param {{schema: object, uiSchema?: object, name?: string,
 *   disabled?: boolean, nodeId?: string}} props
 */
export default function SchemaConfigForm({
  schema,
  uiSchema,
  name = "config",
  disabled = false,
  nodeId,
}) {
  const hasFields =
    schema?.properties && Object.keys(schema.properties).length > 0;
  if (!hasFields) {
    if (schema && typeof schema === "object" && schema.type === "object") {
      return (
        <Typography typography="s1" color="text.secondary">
          This step has no settings.
        </Typography>
      );
    }
    return (
      <SchemaField
        name={name}
        fieldKey="config"
        schema={schema ?? {}}
        ui={uiSchema ?? {}}
        disabled={disabled}
        nodeId={nodeId}
      />
    );
  }
  return (
    <ObjectFields
      name={name}
      schema={schema}
      ui={uiSchema ?? {}}
      disabled={disabled}
      nodeId={nodeId}
    />
  );
}

SchemaConfigForm.propTypes = {
  schema: PropTypes.object,
  uiSchema: PropTypes.object,
  name: PropTypes.string,
  disabled: PropTypes.bool,
  nodeId: PropTypes.string,
};
