import { Box, TextField } from "@mui/material";

import Iconify from "src/components/iconify";
import { SCENARIOS_COPY } from "./scenarios.constants";
import useSearchDraft from "./useSearchDraft";

const SEARCH_OWN_ROW = "@container (max-width: 599px)";
const SETTLE_MS = 300;

interface ScenarioSearchBoxProps {
  readonly query: string;
  readonly onQueryChange: (query: string) => void;
}

export default function ScenarioSearchBox({
  query,
  onQueryChange,
}: ScenarioSearchBoxProps) {
  const search = useSearchDraft(query, onQueryChange, SETTLE_MS);

  return (
    <TextField
      size="small"
      value={search.text}
      onChange={(event) => search.type(event.target.value)}
      // Anything clicked next acts on the text as typed, not on the search before it.
      onBlur={search.commit}
      placeholder={SCENARIOS_COPY.searchPlaceholder}
      InputProps={{
        startAdornment: (
          <Box
            sx={{
              pr: 0.75,
              pl: 0.25,
              display: "flex",
              color: "text.subtitle",
            }}
          >
            <Iconify icon="solar:magnifer-linear" width={13} />
          </Box>
        ),
      }}
      sx={{
        flex: "1 1 110px",
        minWidth: 96,
        maxWidth: 220,
        [SEARCH_OWN_ROW]: {
          flexBasis: "100%",
          width: "100%",
          maxWidth: "none",
        },
      }}
    />
  );
}
