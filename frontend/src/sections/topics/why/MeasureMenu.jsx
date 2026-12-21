import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useLocation, useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  ListSubheader,
  Menu,
  MenuItem,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { enqueueSnackbar } from "src/components/snackbar";
import { SelectText } from "./CompareMenu";
import MenuSearch from "./MenuSearch";
import { askMeasureRequest, useAskMeasures } from "./askMeasures";
import { paths } from "src/routes/paths";
import {
  actionErrorMessage,
  errorStatus,
} from "src/sections/projects/requestErrors";
import {
  VIEWER_CANT_RUN,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import {
  ASK_ANSWER,
  SYSTEM_MEASURES,
  forwardedState,
  isCurrentMeasure,
  isFinalError,
  measureRequest,
  menuMatch,
  metricLabel,
  startExplanation,
  useEvalMeasures,
} from "./whyApi";

// Measure: explain another number over the same windows. Choosing one
// starts that explanation and opens it. The project's evals are read only
// while the menu is open, and a search box at its top filters the numbers
// listed. The button names the number explained now, "Measure Task
// completion".

export const MEASURE_MENU_TITLE = "Explain another number";

// Refusals said next to the control rather than in a toast: the person
// can't fix them by trying again at once.
export const MEASURE_REFUSALS = {
  402: "Insights is not in your organization's plan or license",
  429: "Too many explanations this hour. Try again later",
};

// The Evals group reads the project's evals a page at a time, a page per
// "Load more evals". A refusal hides every eval read before it; a later
// page that failed keeps the pages above it pickable and offers that page
// again. Only once the last page is read does an empty group say why.
function MeasureList({ anchorEl, projectId, explanation, onClose, onPick }) {
  const [query, setQuery] = useState("");
  const evals = useEvalMeasures(projectId);
  const ask = useAskMeasures(projectId);
  const questions = ask.measures.filter((measure) =>
    menuMatch(measure.label, query),
  );
  const refused = evals.isError && isFinalError(errorStatus(evals.error));
  const kept = evals.isSuccess || (evals.isFetchNextPageError && !refused);
  const pages = kept ? evals.data?.pages ?? [] : [];
  const read = pages.flatMap((page) => page.measures);
  // The search filters the numbers listed so far.
  const shown = read.filter((measure) => menuMatch(measure.label, query));
  const systems = SYSTEM_MEASURES.filter((measure) =>
    menuMatch(measure.label, query),
  );
  // Evals were listed, but none with a single value to explain.
  const listed = pages.some((page) => page.listed > 0);
  const more = kept && evals.hasNextPage;
  let moreText = "Load more evals";
  if (evals.isFetchingNextPage) moreText = "Loading more evals";
  else if (evals.isFetchNextPageError) {
    moreText = "Couldn't load more evals. Try again";
  }
  const item = (measure) => (
    <MenuItem
      key={`${measure.type}:${measure.id}`}
      selected={isCurrentMeasure(explanation, measure)}
      onClick={() => onPick(measure)}
    >
      <Typography variant="s1" noWrap>
        {measure.label}
      </Typography>
    </MenuItem>
  );
  return (
    <Menu
      open
      anchorEl={anchorEl}
      onClose={onClose}
      // The search box takes the focus; the arrow keys reach the items.
      autoFocus={false}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      transformOrigin={{ vertical: "top", horizontal: "left" }}
      MenuListProps={{ "aria-label": MEASURE_MENU_TITLE }}
    >
      <MenuSearch value={query} onChange={setQuery} label="Search numbers..." />
      <ListSubheader
        sx={{ typography: "s3", lineHeight: "25px", color: "text.secondary" }}
      >
        Measures
      </ListSubheader>
      {systems.map((measure) => item(measure))}
      {query && systems.length === 0 && (
        <MenuItem disabled>No measures match</MenuItem>
      )}
      <ListSubheader
        sx={{ typography: "s3", lineHeight: "25px", color: "text.secondary" }}
      >
        Evals
      </ListSubheader>
      {evals.isPending && <MenuItem disabled>Loading evals</MenuItem>}
      {evals.isError && !kept && (
        <MenuItem disabled>Couldn&apos;t load evals</MenuItem>
      )}
      {kept && !more && read.length === 0 && (
        <MenuItem disabled>
          {listed
            ? "No evals with one value to explain"
            : "No evals in this project"}
        </MenuItem>
      )}
      {kept && query && read.length > 0 && shown.length === 0 && (
        <MenuItem disabled>No evals match</MenuItem>
      )}
      {shown.map((measure) => item(measure))}
      {more && (
        <MenuItem
          disabled={evals.isFetchingNextPage}
          data-testid="why-measure-more"
          onClick={() => evals.fetchNextPage()}
        >
          <Typography variant="s1">{moreText}</Typography>
        </MenuItem>
      )}
      {/* The project's recent Ask questions, explained over these days. */}
      {questions.length > 0 && (
        <ListSubheader
          sx={{ typography: "s3", lineHeight: "25px", color: "text.secondary" }}
        >
          Ask questions
        </ListSubheader>
      )}
      {questions.map((measure) => (
        <MenuItem
          key={measure.id}
          data-testid="why-measure-ask"
          onClick={() => onPick(measure)}
        >
          <Typography variant="s1" noWrap>
            {measure.label}
          </Typography>
        </MenuItem>
      ))}
    </Menu>
  );
}

MeasureList.propTypes = {
  anchorEl: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  explanation: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
  onPick: PropTypes.func.isRequired,
};

export default function MeasureMenu({ explanation, projectId, busy, setBusy }) {
  const navigate = useNavigate();
  const location = useLocation();
  const canRun = useCanStartRuns();
  const [anchorEl, setAnchorEl] = useState(null);
  const [refusal, setRefusal] = useState("");
  const close = () => setAnchorEl(null);
  // False once the user has moved on from this explanation.
  const mountedRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const pick = async (measure) => {
    close();
    // One start at a time, Compare's included.
    if (busy || isCurrentMeasure(explanation, measure)) return;
    setRefusal("");
    setBusy(true);
    const stillHere = () => mountedRef.current;
    try {
      const started = await startExplanation(
        measure.type === ASK_ANSWER
          ? askMeasureRequest(explanation, measure)
          : measureRequest(explanation, measure),
        // A licence refusal is said here, so the app adds no toast for it.
        { upgradeRefusalHandled: true },
      );
      if (started?.id && stillHere()) {
        // The page it opens keeps this page's way back, and names the
        // number picked while it loads.
        navigate(paths.dashboard.insightsHub.why(projectId, started.id), {
          state: forwardedState(location.state, {
            topic: false,
            name: measure.label,
            lens: null,
          }),
        });
      }
    } catch (err) {
      if (!stillHere()) return;
      const said = MEASURE_REFUSALS[errorStatus(err)];
      if (said) {
        setRefusal(said);
      } else {
        enqueueSnackbar(
          actionErrorMessage(err, {
            fallback: "Couldn't explain this number.",
          }),
          { variant: "error" },
        );
      }
    } finally {
      setBusy(false);
    }
  };

  // A system metric is named as in the menu; an eval keeps its own name.
  const system = SYSTEM_MEASURES.find((measure) =>
    isCurrentMeasure(explanation, measure),
  );
  const label = system?.label ?? (metricLabel(explanation) || "This number");
  return (
    <>
      <Tooltip
        title={canRun ? MEASURE_MENU_TITLE : VIEWER_CANT_RUN}
        describeChild
      >
        {/* Focusable, so the reason shows from the keyboard too. */}
        <Box
          component="span"
          tabIndex={canRun ? undefined : 0}
          sx={{ maxWidth: "100%" }}
        >
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={!canRun || busy}
            aria-haspopup="menu"
            aria-expanded={Boolean(anchorEl)}
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
            data-testid="why-scope-measure"
            sx={{ maxWidth: "100%" }}
            onClick={(event) => setAnchorEl(event.currentTarget)}
          >
            <SelectText label="Measure" value={label} />
          </Button>
        </Box>
      </Tooltip>
      {refusal && (
        <Typography
          variant="s3"
          role="alert"
          data-testid="why-measure-refusal"
          sx={{ color: "status.danger.fg" }}
        >
          {refusal}
        </Typography>
      )}
      {anchorEl && (
        <MeasureList
          anchorEl={anchorEl}
          projectId={projectId}
          explanation={explanation}
          onClose={close}
          onPick={pick}
        />
      )}
    </>
  );
}

MeasureMenu.propTypes = {
  /** The saved explanation whose windows the new one keeps. */
  explanation: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  /** Whether a start from Measure or Compare is still answering. */
  busy: PropTypes.bool.isRequired,
  setBusy: PropTypes.func.isRequired,
};
