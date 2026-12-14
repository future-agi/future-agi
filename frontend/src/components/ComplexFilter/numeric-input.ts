// Kept apart from ./common so form fields can use it without loading the
// filter validation tables.
export const handleNumericInput = (v: string): string => {
  // Allow digits 0-9 and decimal point
  const value = v.replace(/[^0-9.]/g, "");
  // Ensure only one decimal point
  const parts = value.split(".");
  if (parts.length > 2) {
    return parts[0] + "." + parts.slice(1).join("");
  }
  return value;
};
