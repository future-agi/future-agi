import type { TextFieldProps } from "@mui/material";
import type { ComponentType, RefAttributes } from "react";
import type { Control } from "react-hook-form";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import type { AgentFormValues } from "../agentDefinitionSchema";

type FormTextInputProps = Omit<TextFieldProps, "ref"> &
  RefAttributes<HTMLInputElement> & {
    control: Control<AgentFormValues>;
    fieldName: keyof AgentFormValues;
    fieldType?: "text" | "password" | "number";
  };

/** The shared text field, typed for the agent form: its own props aren't. */
const FormTextInput: ComponentType<FormTextInputProps> = FormTextFieldV2;

export default FormTextInput;
