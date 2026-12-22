import React, {
  lazy,
  Suspense,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Badge, ButtonBase } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import TopicsActionSlot from "src/sections/topics/TopicsActionSlot";
import { InertDatePill } from "./HubFrame";
import {
  orgFieldsError,
  orgFieldsStale,
  orgFilterProperties,
  useOrgFilterFields,
} from "./orgFilterApi";

const TraceFilterPanel = lazy(
  () => import("src/sections/projects/LLMTracing/TraceFilterPanel"),
);

// The live pills' shape (topics/explore/TopicsScope.jsx).
const PILL_SX = {
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "6px",
  minHeight: 28,
  gap: 0.75,
  px: 1,
  maxWidth: "100%",
  typography: "s1",
  "&:hover": { bgcolor: "action.hover" },
  "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "border.focus" },
};

/**
 * All projects' date and Filter pills, in the hub header where a project's
 * Topics puts its own. The page reads the past 7 days. Filter opens "Filter
 * all projects": only the System fields two or more projects send, with
 * their values merged across them, and a count over every project. Its
 * filters narrow each project's numbers on the page.
 */
export default function OrgScope({
  range,
  rows,
  onApply,
  matchCount,
  anchor,
  onAnchor,
}) {
  // Once opened, the panel stays mounted and is closed through `open`, so
  // closing it applies an edit still waiting for its debounce.
  const [opened, setOpened] = useState(false);
  const lastAnchor = useRef(null);
  if (anchor) lastAnchor.current = anchor;
  useEffect(() => {
    if (anchor) setOpened(true);
  }, [anchor]);
  const fields = useOrgFilterFields(range);
  const properties = useMemo(
    () => orgFilterProperties(fields.data?.fields),
    [fields.data],
  );
  const staleText = orgFieldsStale(fields.data);
  const applied = rows.length;
  const icon = <Iconify icon="solar:filter-linear" width={14} />;
  return (
    <TopicsActionSlot name="scopeActions">
      <InertDatePill label="Past 7D" tip="All projects shows the past 7 days" />
      <CustomTooltip
        show
        describeChild
        arrow
        placement="bottom"
        title="Filters every project by System fields, such as Model or Status"
      >
        <ButtonBase
          sx={{ ...PILL_SX, ...(anchor && { bgcolor: "action.hover" }) }}
          onClick={(event) => onAnchor(event.currentTarget)}
          aria-label={applied ? `Filter · ${applied} applied` : "Filter"}
          aria-haspopup="dialog"
          aria-expanded={Boolean(anchor)}
        >
          {applied ? (
            <Badge
              variant="dot"
              color="error"
              overlap="circular"
              data-testid="filter-dot"
            >
              {icon}
            </Badge>
          ) : (
            icon
          )}
          Filter
        </ButtonBase>
      </CustomTooltip>
      {(anchor || opened) && (
        <Suspense fallback={null}>
          <TraceFilterPanel
            title="Filter all projects"
            anchorEl={anchor ?? lastAnchor.current}
            open={Boolean(anchor)}
            currentFilters={rows}
            onClose={() => onAnchor(null)}
            onApply={(next) => onApply(next ?? [])}
            properties={properties}
            // A read with no fields yet, the first or a Retry: the panel
            // says it is loading, not "No properties found".
            catalogLoading={fields.isLoading}
            // Fields kept from an earlier read are listed, with a line that
            // says so and Retry.
            catalogError={fields.isError || staleText !== null}
            catalogErrorText={orgFieldsError(fields) ?? staleText}
            onCatalogRetry={() => fields.refetch()}
            skillFields={false}
            aiGrounding="schema"
            aiPlaceholder="Ask AI — e.g. 'show sessions with errors'"
            matchCount={matchCount}
            modeMemoryKey="insights-hub"
            valueListWords
            designedPicker
          />
        </Suspense>
      )}
    </TopicsActionSlot>
  );
}

OrgScope.propTypes = {
  /** The window the page reads, `{start, end}`. */
  range: PropTypes.shape({ start: PropTypes.string, end: PropTypes.string }),
  /** The panel's rows as applied. */
  rows: PropTypes.array.isRequired,
  onApply: PropTypes.func.isRequired,
  /** The footer's count over every project: {matched, total, many}. */
  matchCount: PropTypes.object,
  /** Where the panel shows, shared with the chips; null while closed. */
  anchor: PropTypes.object,
  onAnchor: PropTypes.func.isRequired,
};
