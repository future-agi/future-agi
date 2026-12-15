import { useEffect, useRef } from "react";
import PropTypes from "prop-types";
import { Box, Button, IconButton, Typography } from "@mui/material";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import Iconify from "src/components/iconify";
import useSearchHighlight from "./useSearchHighlight";

export function TraceFindBar({ find }) {
  if (!find.open)
    return (
      <Button
        size="small"
        onClick={find.show}
        sx={(theme) => ({
          alignSelf: "flex-end",
          [theme.breakpoints.down("sm")]: { marginRight: "16px" },
        })}
      >
        Find in trace
      </Button>
    );
  return (
    <Box
      role="search"
      aria-label="Find in trace"
      data-search-skip=""
      sx={(theme) => ({
        p: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        [theme.breakpoints.down("sm")]: { px: "16px" },
      })}
    >
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
        <FormSearchField
          inputRef={find.inputRef}
          searchQuery={find.query}
          placeholder="Find in trace"
          inputProps={{ "aria-label": "Find in trace" }}
          onChange={(event) => find.setQuery(event.target.value)}
          onKeyDown={(event) => {
            if (event.key !== "Enter") return;
            event.preventDefault();
            if (event.shiftKey) find.prev();
            else find.next();
          }}
          sx={{ flex: 1, minWidth: 0 }}
        />
        <Typography
          variant="s3"
          aria-live="polite"
          sx={{ whiteSpace: "nowrap" }}
        >
          {find.count ? find.activeIndex + 1 : 0} of {find.count}
        </Typography>
        <IconButton
          size="small"
          aria-label="Previous match"
          disabled={!find.count}
          onClick={find.prev}
        >
          <Iconify icon="solar:alt-arrow-up-linear" width={16} />
        </IconButton>
        <IconButton
          size="small"
          aria-label="Next match"
          disabled={!find.count}
          onClick={find.next}
        >
          <Iconify icon="solar:alt-arrow-down-linear" width={16} />
        </IconButton>
        <IconButton size="small" aria-label="Close find" onClick={find.close}>
          <Iconify icon="solar:close-circle-linear" width={16} />
        </IconButton>
      </Box>
      <Typography variant="s3" color="text.secondary">
        Searching loaded spans
      </Typography>
    </Box>
  );
}
TraceFindBar.propTypes = { find: PropTypes.object.isRequired };

// A navigation token renews only the highlight owner, not the source DOM or
// its scroll container. This requests a reveal even when the occurrence index
// stays the same; ordinary data rerenders still leave the viewport alone.
function TraceFindHighlight({ containerRef, match, query }) {
  const { setActiveIndex } = useSearchHighlight(containerRef, query);
  useEffect(() => {
    setActiveIndex(match.occurrence);
  }, [match, query, setActiveIndex]);
  return null;
}
TraceFindHighlight.propTypes = {
  containerRef: PropTypes.object.isRequired,
  match: PropTypes.object.isRequired,
  query: PropTypes.string.isRequired,
};

// Always show the matched field in full, outside the pane's tab/format/filter
// state. This source view makes otherwise collapsed or formatted-away text
// visible without changing the user's preview settings.
export function TraceFindMatch({ match, query }) {
  const ref = useRef(null);
  return (
    <Box
      sx={{
        p: 1.5,
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
      }}
    >
      <TraceFindHighlight
        key={match.navigation}
        containerRef={ref}
        match={match}
        query={query}
      />
      <Typography variant="m3">Find result · {match.field}</Typography>
      <Box
        ref={ref}
        data-testid="trace-find-field"
        sx={{ maxHeight: 240, overflow: "auto" }}
      >
        <Typography
          component="pre"
          variant="s1"
          sx={{ m: 0, whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}
        >
          {match.text}
        </Typography>
      </Box>
    </Box>
  );
}
TraceFindMatch.propTypes = {
  match: PropTypes.object.isRequired,
  query: PropTypes.string.isRequired,
};
