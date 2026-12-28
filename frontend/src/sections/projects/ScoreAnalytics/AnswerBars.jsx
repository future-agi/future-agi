import React from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Typography } from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { dsRadius } from "src/theme/ds-tokens";
import { scoreBars } from "./scoreBars";
import { markColor, quietMarkColor } from "./scoreColors";
import { barAnswer } from "./scoreLinks";
import { FOCUS_SX, OpensItems } from "./scoreParts";
import { COUNT_SX, LIST_SX, NUM, Notes, ROW_SX, text12 } from "./ScorePart";
import { beforeName, percent, plural } from "./scoreText";

// How the answers of a score spread: a bar for each, with what it was in the
// period before as a thin line across it. Of several categories one is
// marked: the one the title, the trend and who scored are about.

// A longer text would make an address no browser takes.
const MAX_LINKED_TEXT = 500;

/** The mark of the category the page is about; pressed, it is this one. */
function Follow({ name, isOn, onClick }) {
  const words = isOn
    ? `The title, the trend and who scored are about “${name}”`
    : `Show “${name}” in the title, the trend and who scored`;
  return (
    <CustomTooltip show title={words} placement="top">
      <ButtonBase
        aria-label={words}
        aria-pressed={isOn}
        onClick={onClick}
        data-testid="score-follow"
        sx={{
          alignSelf: "stretch",
          width: 24,
          ml: -0.75,
          borderRadius: `${dsRadius.sm}px`,
          "&:hover": { bgcolor: "action.hover" },
          ...FOCUS_SX,
        }}
      >
        <Box
          sx={{
            width: 12,
            height: 12,
            borderRadius: "50%",
            boxSizing: "border-box",
            borderStyle: "solid",
            borderWidth: isOn ? 4 : 1,
            borderColor: isOn ? markColor : "text.disabled",
          }}
        />
      </ButtonBase>
    </CustomTooltip>
  );
}
Follow.propTypes = {
  name: PropTypes.string.isRequired,
  isOn: PropTypes.bool,
  onClick: PropTypes.func.isRequired,
};

/** Bars with a name, a count and a share, in columns that line up: a name
 * takes what it needs, up to half of the row. */
function Bars({ bars, linksOfBar, isStrong, onFollow }) {
  const top = Math.max(
    ...bars.flatMap((bar) => [bar.share, bar.before ?? 0]),
    Number.MIN_VALUE,
  );
  const width = (share) => `${(share / top) * 100}%`;
  const across = (from) => ({
    gridColumn: `${from} / -1`,
    gridTemplateColumns: "subgrid",
  });
  return (
    <Box
      component="ul"
      sx={{
        ...LIST_SX,
        display: "grid",
        gridTemplateColumns: `${onFollow ? "18px " : ""}fit-content(50%) minmax(40px, 1fr) minmax(24px, auto) minmax(36px, auto)`,
        columnGap: 1.25,
      }}
    >
      {bars.map((bar) => (
        <Box
          component="li"
          key={bar.key}
          sx={{ display: "grid", ...across(1) }}
        >
          {onFollow && (
            <Follow
              name={bar.name}
              isOn={bar.isHeadline}
              onClick={() => onFollow(bar.key)}
            />
          )}
          <OpensItems
            links={linksOfBar(bar)}
            label={`${bar.name}: ${plural(bar.count, "answer")}`}
            data-testid="score-bar"
            sx={{ ...ROW_SX, ...across(onFollow ? 2 : 1) }}
          >
            <OverflowTooltip title={bar.name}>
              <Typography noWrap sx={{ ...text12, ...NUM, minWidth: 64 }}>
                {bar.name}
              </Typography>
            </OverflowTooltip>
            <Box sx={{ position: "relative" }}>
              <Box
                sx={{
                  height: 12,
                  width: width(bar.share),
                  minWidth: bar.count ? 2 : 0,
                  borderRadius: `${dsRadius.xs}px ${dsRadius.sm}px ${dsRadius.sm}px ${dsRadius.xs}px`,
                  bgcolor:
                    isStrong || bar.isHeadline ? markColor : quietMarkColor,
                }}
              />
              {bar.before != null && (
                <Box
                  aria-hidden
                  data-testid="score-bar-before"
                  sx={{
                    position: "absolute",
                    left: width(bar.before),
                    top: -3,
                    bottom: -3,
                    width: 2,
                    ml: "-1px",
                    bgcolor: "text.primary",
                    // Apart from the bar it crosses.
                    boxShadow: (theme) =>
                      `0 0 0 1px ${theme.palette.background.paper}`,
                  }}
                />
              )}
            </Box>
            <Typography sx={COUNT_SX}>{bar.count.toLocaleString()}</Typography>
            <Typography
              sx={{
                ...COUNT_SX,
                color: "text.tertiary",
                whiteSpace: "nowrap",
              }}
            >
              {bar.count ? percent(bar.share) : ""}
            </Typography>
          </OpensItems>
        </Box>
      ))}
    </Box>
  );
}
Bars.propTypes = {
  bars: PropTypes.array.isRequired,
  linksOfBar: PropTypes.func.isRequired,
  isStrong: PropTypes.bool,
  onFollow: PropTypes.func,
};

/** What the thin line across each bar is, beside the title of the bars; null
 * where there is none. */
export function BeforeKey({ details }) {
  if (!details.before_shares?.length) return null;
  return (
    <Typography
      variant="caption"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 0.75,
        color: "text.tertiary",
      }}
    >
      <Box
        component="span"
        aria-hidden
        sx={{ width: 2, height: 12, bgcolor: "text.primary" }}
      />
      {beforeName(details.before_window)}
    </Typography>
  );
}
BeforeKey.propTypes = { details: PropTypes.object.isRequired };

/** `onFollow(category)` makes the page about another one of several. */
export function Answers({ report, linksOf, onFollow }) {
  const { distribution, details } = report;
  const { label } = distribution;
  const bars = scoreBars({ ...report, scale: details.scale });
  const given = bars.reduce((sum, bar) => sum + bar.count, 0);
  const canFollow =
    Boolean(onFollow) && label.type === "categorical" && bars.length > 1;
  return (
    <>
      <Bars
        bars={bars}
        isStrong={distribution.kind === "numeric"}
        linksOfBar={(bar) =>
          linksOf(bar.items, { answer: barAnswer(label.type, bar.bar) })
        }
        onFollow={canFollow ? onFollow : undefined}
      />
      <Notes
        notes={[
          // Several choices in one answer: the shares are of the answers.
          given > distribution.n &&
            "One answer can name several, so these add up to more than 100%.",
          distribution.categories_truncated &&
            `Only the ${distribution.categories.length} most frequent values are shown; rarer values are left out.`,
        ]}
      />
    </>
  );
}
Answers.propTypes = {
  report: PropTypes.object.isRequired,
  linksOf: PropTypes.func.isRequired,
  onFollow: PropTypes.func,
};

/** What was written more than once, most often first. The words are what there
 * is to read: they get the row, and a thin line below it is their share. */
export function SaidMost({ report, linksOf }) {
  const { distribution, details } = report;
  return (
    <Box component="ul" sx={LIST_SX}>
      {details.said_most.map(({ text, n, items }) => (
        <li key={text}>
          <OpensItems
            links={
              text.length > MAX_LINKED_TEXT
                ? []
                : linksOf(items, {
                    answer: barAnswer("text", { value: text }),
                  })
            }
            label={`${text}: ${plural(n, "answer")}`}
            data-testid="score-bar"
            sx={{
              ...ROW_SX,
              py: 0.75,
              rowGap: 0.5,
              alignItems: "baseline",
              gridTemplateColumns:
                "minmax(0, 1fr) minmax(24px, auto) minmax(36px, auto)",
            }}
          >
            <Typography
              sx={{
                ...text12,
                overflowWrap: "anywhere",
                display: "-webkit-box",
                WebkitLineClamp: 2,
                WebkitBoxOrient: "vertical",
                overflow: "hidden",
              }}
            >
              {text}
            </Typography>
            <Typography sx={COUNT_SX}>{n.toLocaleString()}</Typography>
            <Typography sx={{ ...COUNT_SX, color: "text.tertiary" }}>
              {percent(n / distribution.n)}
            </Typography>
            <Box
              aria-hidden
              sx={{
                gridColumn: "1 / -1",
                height: 4,
                borderRadius: `${dsRadius.xs}px`,
                bgcolor: "border.subtle",
              }}
            >
              <Box
                sx={{
                  height: 1,
                  width: `${(n / distribution.n) * 100}%`,
                  borderRadius: "inherit",
                  bgcolor: markColor,
                }}
              />
            </Box>
          </OpensItems>
        </li>
      ))}
    </Box>
  );
}
SaidMost.propTypes = {
  report: PropTypes.object.isRequired,
  linksOf: PropTypes.func.isRequired,
};
