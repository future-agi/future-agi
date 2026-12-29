import { Button, Stack } from "@mui/material";
import type useTraceSelection from "./useTraceSelection";

const buttonSx = { minWidth: 0 };

// What the ticks cover once they fill the page or match every call.
export default function TraceSelectionBanner({
  selection: { allMatching, tickedIds, pageIds, clear, selectAllMatching },
  count,
  unitSingular,
  unitPlural,
}: {
  selection: ReturnType<typeof useTraceSelection>;
  count: number;
  unitSingular: string;
  unitPlural: string;
}) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      justifyContent="center"
      flexWrap="wrap"
      gap={1}
      sx={{
        px: 2,
        py: 0.75,
        typography: "s3",
        color: "text.subtitle",
        bgcolor: "background.neutral",
        borderTop: "1px solid",
        borderBottom: "1px solid",
        borderColor: "divider",
      }}
    >
      {allMatching ? (
        <>
          <span>
            {`All ${count.toLocaleString()} matching ${unitPlural} are selected${
              tickedIds.length ? ` except ${tickedIds.length} you unticked` : ""
            }.`}
          </span>
          <Button size="small" onClick={clear} sx={buttonSx}>
            Clear selection
          </Button>
        </>
      ) : (
        <>
          <span>
            {pageIds.length === 1
              ? `The 1 ${unitSingular} on this page is selected.`
              : `All ${pageIds.length} ${unitPlural} on this page are selected.`}
          </span>
          <Button size="small" onClick={selectAllMatching} sx={buttonSx}>
            {`Select all ${count.toLocaleString()} matching ${unitPlural}`}
          </Button>
        </>
      )}
    </Stack>
  );
}
