import { useState } from "react";
import type { ChangeEvent } from "react";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { useDebouncedFunction } from "src/hooks/use-debounced-function";

const SEARCH_DEBOUNCE_MS = 300;
const ONE_SEARCH = () => "search";

interface DebouncedSearchFieldProps {
  label: string;
  onSearch: (text: string) => void;
  initialText?: string;
  maxLength?: number;
  sx?: object;
}

// Holds the text being typed, so only the settled search renders the screen.
export default function DebouncedSearchField({
  label,
  onSearch,
  initialText = "",
  maxLength,
  sx,
}: DebouncedSearchFieldProps) {
  const [text, setText] = useState(initialText);
  const report = useDebouncedFunction(onSearch, SEARCH_DEBOUNCE_MS, ONE_SEARCH);
  return (
    <FormSearchField
      placeholder={label}
      searchQuery={text}
      onChange={(event: ChangeEvent<HTMLInputElement>) => {
        setText(event.target.value);
        report(event.target.value);
      }}
      inputProps={{ "aria-label": label, maxLength }}
      sx={sx}
    />
  );
}
