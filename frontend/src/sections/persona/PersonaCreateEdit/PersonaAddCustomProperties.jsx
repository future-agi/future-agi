import { Box, Button, IconButton, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import {
  CustomPersonaAccordion,
  CustomPersonaAccordionContent,
  CustomPersonaAccordionHeader,
} from "./PersonCustomComponents";
import SvgColor from "src/components/svg-color";
import { useFieldArray, useFormContext, useWatch } from "react-hook-form";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import { getRandomId } from "src/utils/utils";
import Iconify from "src/components/iconify";

const CustomPropertyRow = ({ index, onRemoveProperty }) => {
  const { control, setValue } = useFormContext();
  const watchedValues = useWatch({
    control,
    name: `customProperties.${index}.values`,
  });
  const values =
    Array.isArray(watchedValues) && watchedValues.length > 0
      ? watchedValues
      : [""];

  const handleAddValue = () => {
    setValue(`customProperties.${index}.values`, [...values, ""], {
      shouldDirty: true,
    });
  };

  const handleRemoveValue = (valueIndex) => {
    if (values.length <= 1) return;
    setValue(
      `customProperties.${index}.values`,
      values.filter((_, idx) => idx !== valueIndex),
      { shouldDirty: true },
    );
  };

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
      }}
    >
      <Box sx={{ display: "flex", gap: "12px", alignItems: "flex-start" }}>
        <FormTextFieldV2
          label="Property Name"
          control={control}
          fieldName={`customProperties.${index}.key`}
          size="small"
          fullWidth
          placeholder="Enter property name"
          required
        />
        <IconButton
          aria-label="Remove property"
          onClick={() => onRemoveProperty(index)}
          sx={{
            color: "text.primary",
            mt: 2.5,
          }}
        >
          <Iconify icon="solar:close-linear" />
        </IconButton>
      </Box>

      <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
        {values.map((_, valueIndex) => (
          <Box
            key={valueIndex}
            sx={{ display: "flex", gap: "12px", alignItems: "center" }}
          >
            <FormTextFieldV2
              label={valueIndex === 0 ? "Value" : `Value ${valueIndex + 1}`}
              control={control}
              fieldName={`customProperties.${index}.values.${valueIndex}`}
              size="small"
              fullWidth
              placeholder="Enter value"
              required
            />
            {values.length > 1 && (
              <IconButton
                aria-label={`Remove value ${valueIndex + 1}`}
                onClick={() => handleRemoveValue(valueIndex)}
                sx={{
                  color: "text.secondary",
                  mt: 2.5,
                }}
              >
                <Iconify icon="solar:close-linear" />
              </IconButton>
            )}
          </Box>
        ))}
      </Box>

      <Box>
        <Button
          variant="text"
          color="primary"
          size="small"
          onClick={handleAddValue}
          startIcon={<SvgColor src="/assets/icons/components/ic_add.svg" />}
        >
          Add value
        </Button>
      </Box>
    </Box>
  );
};

CustomPropertyRow.propTypes = {
  index: PropTypes.number.isRequired,
  onRemoveProperty: PropTypes.func.isRequired,
};

const PersonaAddCustomProperties = () => {
  const { control } = useFormContext();

  const { fields, append, remove } = useFieldArray({
    control,
    name: "customProperties",
  });

  return (
    <Box>
      <CustomPersonaAccordion disableGutters>
        <CustomPersonaAccordionHeader
          expandIcon={
            <SvgColor src="/assets/icons/custom/lucide--chevron-down.svg" />
          }
        >
          Add custom properties
        </CustomPersonaAccordionHeader>
        <CustomPersonaAccordionContent>
          <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
            <Typography
              variant="s1_2"
              color="text.secondary"
              fontWeight="fontWeightMedium"
            >
              Define keys and values
            </Typography>
            {fields.map((field, index) => (
              <CustomPropertyRow
                key={field.id}
                index={index}
                onRemoveProperty={remove}
              />
            ))}
            <Box>
              <Button
                variant="outlined"
                color="primary"
                size="small"
                onClick={() =>
                  append({ key: "", values: [""], id: getRandomId() })
                }
                startIcon={
                  <SvgColor src="/assets/icons/components/ic_add.svg" />
                }
              >
                Add
              </Button>
            </Box>
          </Box>
        </CustomPersonaAccordionContent>
      </CustomPersonaAccordion>
    </Box>
  );
};

export default PersonaAddCustomProperties;
