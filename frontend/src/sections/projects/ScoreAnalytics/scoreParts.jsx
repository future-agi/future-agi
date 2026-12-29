import React, {
  createContext,
  forwardRef,
  useContext,
  useId,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Box, Link, Menu, MenuItem, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { dsRadius } from "src/theme/ds-tokens";
import { barHeights, isHeadlineBar, spreadNames } from "./scoreBars";
import { markColor, quietMarkColor } from "./scoreColors";
import { answerName, giverShort } from "./scoreText";
import { itemKey } from "./ownAnswer";

// Small pieces the Annotation scores page is made of.

export const FOCUS_SX = {
  "&:focus-visible": {
    outline: "2px solid",
    outlineColor: (theme) => theme.palette.border.focus,
    outlineOffset: -2,
  },
};
/** A row or bar that opens something. */
export const OPENS_SX = {
  color: "inherit",
  textDecoration: "none",
  font: "inherit",
  textAlign: "left",
  border: 0,
  m: 0,
  bgcolor: "transparent",
  cursor: "pointer",
  borderRadius: `${dsRadius.sm}px`,
  "&:hover": { bgcolor: "action.hover" },
  ...FOCUS_SX,
};
export const TEXT_LINK_SX = {
  color: "text.primary",
  textDecoration: "underline",
  textDecorationColor: (theme) => theme.palette.text.disabled,
  textUnderlineOffset: "3px",
  "&:hover": { textDecorationColor: (theme) => theme.palette.text.primary },
  ...FOCUS_SX,
};

const TYPE_ICONS = {
  thumbs_up_down: ["solar:like-linear", "Thumbs up or down"],
  star: ["solar:star-linear", "Stars"],
  numeric: ["solar:hashtag-linear", "A number"],
  categorical: ["solar:tag-linear", "Categories"],
  text: ["solar:document-text-linear", "Written answers"],
};

export function ScoreTypeIcon({ type }) {
  const [icon, name] = TYPE_ICONS[type] || TYPE_ICONS.text;
  return (
    <CustomTooltip show title={name}>
      <Box
        component="span"
        role="img"
        aria-label={name}
        sx={{ display: "inline-flex", color: "text.tertiary", flexShrink: 0 }}
      >
        <Iconify icon={icon} width={15} />
      </Box>
    </CustomTooltip>
  );
}
ScoreTypeIcon.propTypes = { type: PropTypes.string.isRequired };

const STEPS = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 };

/**
 * Many marks, one stop of the Tab key: the arrow keys move between them, Home
 * and End go to the first and last. Spread `group` on what holds them and
 * `item(index, canFocus)` on each.
 */
export function useOneTabStop() {
  const [current, setCurrent] = useState(null);
  const first = useRef(null);
  first.current = null;
  const onKeyDown = (event) => {
    const isEnd = event.key === "Home" || event.key === "End";
    if (!STEPS[event.key] && !isEnd) return;
    const stops = [...event.currentTarget.querySelectorAll("[data-stop]")];
    const at = stops.indexOf(event.target.closest("[data-stop]"));
    if (at < 0) return;
    event.preventDefault();
    const next = isEnd
      ? event.key === "Home"
        ? 0
        : stops.length - 1
      : at + STEPS[event.key];
    stops[next]?.focus();
  };
  return {
    group: { onKeyDown },
    item: (index, canFocus = true) => {
      if (!canFocus) return {};
      if (first.current == null) first.current = index;
      return {
        "data-stop": index,
        tabIndex: index === (current ?? first.current) ? 0 : -1,
        onFocus: () => setCurrent(index),
      };
    },
  };
}

/** What a listed trace, span or session does when it is pressed: the page
 * opens it beside the list it is in (OpenedItem). */
export const OpenItemContext = createContext(null);

/**
 * A link to one listed trace, span or session. A plain click opens it here,
 * with the rest of `entries` to step through (and what is not listed yet:
 * `more`, { total, read }); any other way of opening a link goes to its page
 * (`href`).
 */
export const ItemLink = forwardRef(function ItemLink(
  { entries, index, more, href, children, sx, ...other },
  ref,
) {
  const open = useContext(OpenItemContext);
  return (
    <Box
      ref={ref}
      component={RouterLink}
      to={href ?? ""}
      data-item={itemKey(entries[index].item)}
      onClick={(event) => {
        if (
          !open ||
          !href ||
          event.button !== 0 ||
          event.metaKey ||
          event.ctrlKey ||
          event.shiftKey ||
          event.altKey
        )
          return;
        event.preventDefault();
        open(entries, index, { more, opener: event.currentTarget });
      }}
      sx={sx}
      {...other}
    >
      {children}
    </Box>
  );
});
ItemLink.propTypes = {
  entries: PropTypes.array.isRequired,
  index: PropTypes.number.isRequired,
  more: PropTypes.object,
  href: PropTypes.string,
  children: PropTypes.node,
  sx: PropTypes.object,
};

/**
 * A mark that opens what it counts. With one kind behind it (traces, say) it
 * is a link to that list; with several it opens a menu that names each list
 * and how many it holds; with none it is not a control.
 *   links: scoreLinks.openLinks()
 */
export function OpensItems({ links, label, title, sx, children, ...other }) {
  const [anchor, setAnchor] = useState(null);
  const menuId = useId();
  if (!links?.length)
    return (
      <Box sx={sx} {...other}>
        {children}
      </Box>
    );
  const opens = links.map((link) => link.text).join(", ");
  const name = `${label}. Opens ${opens}`;
  const tip = title ?? `Opens ${opens}`;
  if (links.length === 1)
    return (
      <CustomTooltip show title={tip} placement="top">
        <Box
          component={RouterLink}
          to={links[0].href}
          aria-label={name}
          sx={{ ...OPENS_SX, ...sx }}
          {...other}
        >
          {children}
        </Box>
      </CustomTooltip>
    );
  return (
    <>
      <CustomTooltip show title={anchor ? "" : tip} placement="top">
        <Box
          component="button"
          type="button"
          aria-label={name}
          aria-haspopup="menu"
          aria-expanded={anchor ? "true" : undefined}
          aria-controls={anchor ? menuId : undefined}
          onClick={(event) => setAnchor(event.currentTarget)}
          sx={{ ...OPENS_SX, ...sx }}
          {...other}
        >
          {children}
        </Box>
      </CustomTooltip>
      <Menu
        id={menuId}
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
      >
        {links.map((link) => (
          <MenuItem key={link.key} component={RouterLink} to={link.href}>
            {link.text}
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}
OpensItems.propTypes = {
  links: PropTypes.array,
  label: PropTypes.string.isRequired,
  title: PropTypes.node,
  sx: PropTypes.object,
  children: PropTypes.node,
};

/** Who said what of one thing: "Asha Thumbs up", marked where they said why
 * (`marksComment`, where the words themselves are not beside it). */
export function AnswerChip({ answer, type, scale, marksComment = false }) {
  const isMarked = marksComment && Boolean(answer.comment);
  const chip = (
    <Box
      component="span"
      sx={{
        fontSize: 12,
        lineHeight: "18px",
        px: 0.75,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: `${dsRadius.sm}px`,
        whiteSpace: "nowrap",
        color: "text.secondary",
        // End users stand apart from the reviewers beside them.
        ...(answer.score_source !== "human" && {
          bgcolor: "background.neutral",
        }),
      }}
    >
      {giverShort(answer)}{" "}
      <Box component="span" sx={{ color: "text.primary", fontWeight: 600 }}>
        {answerName(type, answer, scale)}
      </Box>
      {isMarked && (
        <Box
          component="span"
          role="img"
          aria-label="with a comment"
          sx={{ display: "inline-flex", verticalAlign: "-2px", ml: 0.5 }}
        >
          <Iconify icon="solar:chat-line-linear" width={12} />
        </Box>
      )}
    </Box>
  );
  if (!isMarked) return chip;
  return (
    <CustomTooltip show describeChild title={`“${answer.comment}”`}>
      {chip}
    </CustomTooltip>
  );
}
AnswerChip.propTypes = {
  answer: PropTypes.object.isRequired,
  type: PropTypes.string.isRequired,
  scale: PropTypes.object,
  marksComment: PropTypes.bool,
};

/** "271 traces, 9 spans and 4 sessions", each a link to its list. */
export function ItemsInText({ links }) {
  return links.map((link, index) => (
    <React.Fragment key={link.key}>
      {index > 0 && (index === links.length - 1 ? " and " : ", ")}
      <Link component={RouterLink} to={link.href} sx={TEXT_LINK_SX}>
        {link.text}
      </Link>
    </React.Fragment>
  ));
}
ItemsInText.propTypes = { links: PropTypes.array.isRequired };

/** Words with more behind them, on hover and on focus. A finger has neither:
 * a tap writes it out below the words, and another puts it away. */
export function Hint({ title, children, sx }) {
  const [isOut, setIsOut] = useState(false);
  if (!title) return children;
  return (
    <>
      <CustomTooltip show describeChild title={title}>
        <Box
          component="span"
          tabIndex={0}
          onPointerUp={(event) => {
            if (event.pointerType === "touch") setIsOut((shown) => !shown);
          }}
          sx={{
            borderBottom: "1px dotted",
            borderColor: "text.disabled",
            cursor: "help",
            ...FOCUS_SX,
            ...sx,
          }}
        >
          {children}
        </Box>
      </CustomTooltip>
      {isOut && (
        <Box
          component="span"
          role="note"
          sx={{ display: "block", color: "text.tertiary", mt: 0.25 }}
        >
          {title}
        </Box>
      )}
    </>
  );
}
Hint.propTypes = {
  title: PropTypes.node,
  children: PropTypes.node,
  sx: PropTypes.object,
};

/** A share as one line of two parts. */
export function ShareLine({ share, height = 8 }) {
  const width = Math.max(0, Math.min(1, share ?? 0)) * 100;
  return (
    <Box
      aria-hidden
      sx={{
        height,
        borderRadius: `${dsRadius.xs}px`,
        bgcolor: quietMarkColor,
        overflow: "hidden",
        ...(width > 0 &&
          width < 100 && {
            display: "flex",
            gap: "2px",
            bgcolor: "transparent",
          }),
      }}
    >
      <Box
        sx={{
          height: 1,
          width: `${width}%`,
          bgcolor: markColor,
          borderRadius: `${dsRadius.xs}px`,
        }}
      />
      {width > 0 && width < 100 && (
        <Box
          sx={{
            flex: 1,
            bgcolor: quietMarkColor,
            borderRadius: `${dsRadius.xs}px`,
          }}
        />
      )}
    </Box>
  );
}
ShareLine.propTypes = { share: PropTypes.number, height: PropTypes.number };

const clamp = (share) => Math.max(0, Math.min(1, share)) * 100;

/** Whether results of this kind have a line to stand on: a share has, and a
 * number whose score says how low and how high it goes. */
export const hasLine = ({ kind }, scale) =>
  kind === "categorical" ||
  (kind === "numeric" && scale?.min != null && scale?.max != null);

const placeOn = (value, isShare, scale) => {
  const from = isShare ? 0 : scale.min;
  const to = isShare ? 1 : scale.max;
  return `${clamp((value - from) / (to - from || 1))}%`;
};

/** Over a column of ResultLines: what the line down through them is, where it
 * stands. */
export function AllLabel({ value, isShare, scale, children }) {
  return (
    <Box sx={{ position: "relative", height: 16 }}>
      <Typography
        variant="caption"
        sx={{
          position: "absolute",
          // Inside the column at its ends too.
          left: `clamp(24px, ${placeOn(value, isShare, scale)}, calc(100% - 24px))`,
          transform: "translateX(-50%)",
          color: "text.tertiary",
          whiteSpace: "nowrap",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {children}
      </Typography>
    </Box>
  );
}
AllLabel.propTypes = {
  value: PropTypes.number.isRequired,
  isShare: PropTypes.bool,
  scale: PropTypes.object,
  children: PropTypes.node,
};

/**
 * One result on the line of all it can be: a share as a bar of two parts, a
 * number as a dot on its scale. `all` is the result of everybody, a line down
 * through the rows. As tall as its row.
 */
export function ResultLine({ value, all, isShare, scale }) {
  if (value == null) return null;
  return (
    <Box
      aria-hidden
      data-testid="score-line"
      sx={{ position: "relative", height: 28, minWidth: 0 }}
    >
      {all != null && (
        <Box
          sx={{
            position: "absolute",
            left: placeOn(all, isShare, scale),
            top: 0,
            bottom: 0,
            width: "1px",
            bgcolor: "text.disabled",
          }}
        />
      )}
      <Box sx={{ position: "absolute", left: 0, right: 0, top: 11 }}>
        {isShare ? (
          <ShareLine share={value} height={6} />
        ) : (
          <Box sx={{ height: 2, mt: "2px", bgcolor: "divider" }} />
        )}
      </Box>
      {!isShare && (
        <Box
          sx={{
            position: "absolute",
            left: placeOn(value, isShare, scale),
            top: 9,
            width: 10,
            height: 10,
            ml: "-5px",
            borderRadius: "50%",
            bgcolor: markColor,
            boxShadow: (theme) => `0 0 0 2px ${theme.palette.background.paper}`,
          }}
        />
      )}
    </Box>
  );
}
ResultLine.propTypes = {
  value: PropTypes.number,
  all: PropTypes.number,
  isShare: PropTypes.bool,
  scale: PropTypes.object,
};

/** The small drawing of a row: how the answers spread, in the colours of the
 * score's own page. On hover it names every bar. */
export function MiniSpread({ row }) {
  const { spread, label } = row;
  if (!spread?.length) return null;
  const heights = barHeights(spread.map((bar) => bar.count));
  const names = spreadNames(row);
  return (
    <CustomTooltip
      show
      title={
        <Box
          component="span"
          sx={{
            display: "grid",
            gridTemplateColumns: "minmax(0, max-content) auto",
            columnGap: 1.5,
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {names.map(({ name, share }, index) => (
            // eslint-disable-next-line react/no-array-index-key
            <React.Fragment key={index}>
              <span>{name}</span>
              <Box component="span" sx={{ textAlign: "right" }}>
                {share}
              </Box>
            </React.Fragment>
          ))}
        </Box>
      }
    >
      <Box aria-hidden data-testid="score-spread">
        {label.type === "thumbs_up_down" ? (
          <Box sx={{ py: 0.75 }}>
            <ShareLine share={row.headline.value} />
          </Box>
        ) : (
          <Box
            sx={{
              display: "flex",
              alignItems: "flex-end",
              gap: "2px",
              height: 22,
            }}
          >
            {spread.map((bar, index) => (
              <Box
                // eslint-disable-next-line react/no-array-index-key
                key={index}
                sx={{
                  flex: 1,
                  height: `${heights[index]}%`,
                  minHeight: "1px",
                  borderRadius: `${dsRadius.xs}px ${dsRadius.xs}px 0 0`,
                  bgcolor: bar.count
                    ? row.kind === "numeric" || isHeadlineBar(row, bar)
                      ? markColor
                      : quietMarkColor
                    : "divider",
                }}
              />
            ))}
          </Box>
        )}
      </Box>
    </CustomTooltip>
  );
}
MiniSpread.propTypes = { row: PropTypes.object.isRequired };
