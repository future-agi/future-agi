import React, { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useLocation, useNavigate } from "react-router-dom";
import {
  Box,
  Divider,
  IconButton,
  InputAdornment,
  ListItemIcon,
  ListItemText,
  ListSubheader,
  MenuItem,
  MenuList,
  Popover,
  Skeleton,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { HUB_TABS, hubPath } from "src/sections/insights-hub/insightsHubLinks";
import { compactCount, liveTopicHref } from "../live/liveModel";
import {
  TOPIC_BACK_PARAM,
  TOPIC_FILTER_PARAM,
  TOPIC_NAME_PARAM,
  readTopicFilter,
  topicParam,
  withoutTopicFilter,
} from "../topicSessionsLink";
import { useLensTopics } from "./useObserveTopicColumn";

// The Topic column's header: its name, and a menu that filters the list to
// one topic (the topics of each lens, most first, with a search), opens
// Topics, or clears the topic filter. The filter rides in the address as
// the list's `topic` parameter, the same one a topic's "Open in Sessions"
// sets, so the "Topic is <name>" bar above the list and its count follow.

export const HEADER_TIP =
  "New column from Insights › Topics. Click to filter by topic.";

/** The menu's rows for one lens: its topics, most first, matching `words`. */
export function lensMenuTopics(overview, words = "") {
  const query = words.trim().toLowerCase();
  return (overview?.topics ?? [])
    .filter(
      (topic) =>
        topic?.id &&
        topic.name &&
        (!query || topic.name.toLowerCase().includes(query)),
    )
    .sort((a, b) => (b.sessions ?? 0) - (a.sessions ?? 0));
}

/** The address of the list filtered to a topic, keeping its other params. */
export function topicFilterSearch(search, { projectId, lens, topic }) {
  const param = topicParam(lens, topic.id);
  if (!param) return null;
  const params = new URLSearchParams(withoutTopicFilter(search));
  params.set(TOPIC_FILTER_PARAM, param);
  params.set(TOPIC_NAME_PARAM, String(topic.name ?? "").slice(0, 160));
  params.set(TOPIC_BACK_PARAM, liveTopicHref(projectId, lens, topic.id));
  return `?${params}`;
}

export default function TopicColumnHeader({ displayName, projectId, lenses }) {
  const anchor = useRef(null);
  const [open, setOpen] = useState(false);
  const [words, setWords] = useState("");
  const location = useLocation();
  const navigate = useNavigate();
  const active = readTopicFilter(location.search);
  const reads = useLensTopics(projectId, lenses, open);
  const close = () => {
    setOpen(false);
    setWords("");
  };
  const pick = (lens, topic) => {
    const search = topicFilterSearch(location.search, {
      projectId,
      lens,
      topic,
    });
    close();
    if (!search) return;
    navigate({ pathname: location.pathname, search });
    enqueueSnackbar(`Topic is ${topic.name}`, { variant: "info" });
  };
  const clear = () => {
    close();
    navigate(
      {
        pathname: location.pathname,
        search: withoutTopicFilter(location.search),
      },
      { replace: true },
    );
    enqueueSnackbar("Topic filter removed", { variant: "info" });
  };
  const groups = useMemo(
    () =>
      (lenses ?? []).map((lens, index) => ({
        lens,
        failed: reads.isError[index],
        topics: reads.data[index]
          ? lensMenuTopics(reads.data[index], words)
          : null,
      })),
    [lenses, reads.data, reads.isError, words],
  );
  const label = displayName || "Topic";
  const openMenu = () => setOpen(true);
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        width: "100%",
        minWidth: 0,
      }}
    >
      <Tooltip title={HEADER_TIP} arrow describeChild>
        <Box
          role="button"
          tabIndex={0}
          aria-haspopup="menu"
          onClick={openMenu}
          onKeyDown={(event) => {
            if (event.key === "Enter" || event.key === " ") {
              event.preventDefault();
              openMenu();
            }
          }}
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            minWidth: 0,
            cursor: "pointer",
          }}
        >
          <Iconify
            icon="solar:widget-4-linear"
            width={16}
            sx={{ color: "text.primary", flexShrink: 0 }}
          />
          <Typography
            variant="s1"
            fontWeight="fontWeightMedium"
            color={active ? "text.primary" : "text.secondary"}
            noWrap
          >
            {label}
          </Typography>
        </Box>
      </Tooltip>
      <IconButton
        size="small"
        ref={anchor}
        onClick={openMenu}
        aria-label="Topic column menu"
        aria-haspopup="menu"
        aria-expanded={open ? "true" : undefined}
      >
        <Iconify icon="solar:menu-dots-vertical-linear" />
      </IconButton>
      <Popover
        open={open}
        anchorEl={anchor.current}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{
          paper: {
            sx: {
              width: 280,
              maxHeight: 420,
              display: "flex",
              flexDirection: "column",
            },
          },
        }}
      >
        <MenuList dense aria-label="Topic column" sx={{ flexShrink: 0 }}>
          {active && (
            <MenuItem onClick={clear}>
              <ListItemIcon>
                <Iconify icon="solar:close-circle-linear" width={16} />
              </ListItemIcon>
              <ListItemText>Clear topic filter</ListItemText>
            </MenuItem>
          )}
          <MenuItem
            onClick={() => {
              close();
              navigate(hubPath(projectId, HUB_TABS.TOPICS));
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:widget-4-linear" width={16} />
            </ListItemIcon>
            <ListItemText>Open Topics</ListItemText>
          </MenuItem>
        </MenuList>
        <Divider />
        <Box sx={{ p: 1, flexShrink: 0 }}>
          <TextField
            size="small"
            fullWidth
            autoFocus
            value={words}
            onChange={(event) => setWords(event.target.value)}
            onKeyDown={(event) => event.stopPropagation()}
            placeholder="Search topics…"
            inputProps={{ "aria-label": "Search topics" }}
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <Iconify
                    icon="solar:magnifier-linear"
                    width={16}
                    sx={{ color: "text.disabled" }}
                  />
                </InputAdornment>
              ),
            }}
          />
        </Box>
        <MenuList
          dense
          aria-label="Topics"
          sx={{ overflowY: "auto", flex: 1, pt: 0 }}
        >
          {groups.flatMap(({ lens, topics, failed }) => {
            const rows = [
              <ListSubheader key={`lens-${lens.id}`} disableSticky>
                {lens.name || lens.id}
              </ListSubheader>,
            ];
            if (failed) {
              rows.push(
                <MenuItem key={`failed-${lens.id}`} disabled>
                  <ListItemText>Couldn’t load these topics</ListItemText>
                </MenuItem>,
              );
            } else if (!topics) {
              rows.push(
                <Box key={`loading-${lens.id}`} sx={{ px: 2, py: 0.5 }}>
                  <Skeleton variant="text" width="70%" />
                  <Skeleton variant="text" width="55%" />
                </Box>,
              );
            } else if (!topics.length) {
              rows.push(
                <MenuItem key={`none-${lens.id}`} disabled>
                  <ListItemText>
                    {words.trim() ? "No topics match" : "No topics yet"}
                  </ListItemText>
                </MenuItem>,
              );
            } else {
              topics.forEach((topic) => {
                const selected =
                  active?.lens === lens.id && active?.topicId === topic.id;
                rows.push(
                  <MenuItem
                    key={`${lens.id}-${topic.id}`}
                    selected={selected}
                    onClick={() => pick(lens.id, topic)}
                  >
                    <ListItemText
                      primaryTypographyProps={{ noWrap: true }}
                      primary={topic.name}
                    />
                    <Typography
                      variant="s3"
                      color="text.secondary"
                      sx={{ ml: 1, fontVariantNumeric: "tabular-nums" }}
                    >
                      {compactCount(topic.sessions)}
                    </Typography>
                  </MenuItem>,
                );
              });
            }
            return rows;
          })}
        </MenuList>
      </Popover>
    </Box>
  );
}

TopicColumnHeader.propTypes = {
  displayName: PropTypes.string,
  projectId: PropTypes.string.isRequired,
  // The project's Topics lenses ({id, name}), map-only lens left out.
  lenses: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, name: PropTypes.string }),
  ),
};
