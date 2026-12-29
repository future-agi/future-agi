import { type Control, useController } from "react-hook-form";
import { Field, type FieldProps } from "../../forms/bits/Field";
import type { ImageWorldFormValues } from "./imageWorldFormSchema";

export type ImageFormControl = Control<ImageWorldFormValues>;

interface ImageFormFieldProps extends Omit<FieldProps, "value" | "onChange"> {
  control: ImageFormControl;
  name: keyof ImageWorldFormValues;
  onEdited?: () => void;
}

export default function ImageFormField({
  control,
  name,
  onEdited,
  ...props
}: ImageFormFieldProps) {
  const { field } = useController({ control, name });
  return (
    <Field
      {...props}
      value={field.value}
      onChange={(value) => {
        field.onChange(value);
        onEdited?.();
      }}
    />
  );
}
