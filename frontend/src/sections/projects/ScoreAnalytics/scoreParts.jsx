import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import { Box, Link, Menu, MenuItem } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { dsRadius } from "src/theme/ds-tokens";
import { barHeights, isHeadlineBar } from "./scoreBars";
import { markColor, quietMarkColor } from "./scoreColors";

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

/** Words with more behind them, on hover and on focus. */
export function Hint({ title, children, sx }) {
  if (!title) return children;
  return (
    <CustomTooltip show describeChild title={title}>
      <Box
        component="span"
        tabIndex={0}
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

/** The small drawing of a row: how the answers spread. */
export function MiniSpread({ row }) {
  const { spread, label } = row;
  if (!spread?.length) return null;
  if (label.type === "thumbs_up_down")
    return <ShareLine share={row.headline.value} />;
  const heights = barHeights(spread.map((bar) => bar.count));
  return (
    <Box
      aria-hidden
      sx={{ display: "flex", alignItems: "flex-end", gap: "2px", height: 22 }}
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
              ? isHeadlineBar(row, bar)
                ? markColor
                : quietMarkColor
              : "divider",
          }}
        />
      ))}
    </Box>
  );
}
MiniSpread.propTypes = { row: PropTypes.object.isRequired };
