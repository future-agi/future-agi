import PropTypes from "prop-types";
import { useState } from "react";
import { Box, ButtonBase, InputBase, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import SoonTag from "../components/SoonTag";
import LogoTile from "./LogoTile";
import UiOnlyFlag from "../components/UiOnlyFlag";
import { SHOW_UI_ONLY_FLOWS } from "../uiOnlyFeatures";
import {
  CATALOG_ITEMS,
  CATALOG_TABS,
  CODE_SECTIONS,
  searchCatalog,
} from "./buildDrawerCatalog";
import {
  CONNECT_BTN_SX,
  LINK_SX,
  PANEL_SX,
  T12,
  T13,
  chipSx,
  focusRing,
} from "./drawerStyles";
import { SectionHead } from "./starts/startBits";

function WayRow({ item, onPick, compact, selected = false }) {
  const live = Boolean(item.setup && !item.setup.uiOnly);
  const body = (
    <>
      <LogoTile logo={item.logo} icon={item.icon} />
      <Box flex={1} minWidth={0} sx={{ textAlign: "left" }}>
        <Typography noWrap sx={{ ...T13, fontWeight: 500 }}>
          {item.name}
        </Typography>
        {!compact && live && item.next && (
          <Typography noWrap sx={{ ...T12, color: "text.secondary" }}>
            {item.next}
          </Typography>
        )}
      </Box>
      {live ? (
        <Box
          component="span"
          sx={{
            ...CONNECT_BTN_SX,
            display: "inline-flex",
            alignItems: "center",
            justifyContent: "center",
            gap: 0.5,
            flexShrink: 0,
            ...(selected && { borderColor: "text.primary" }),
          }}
        >
          {selected ? (
            <>
              <Iconify icon="solar:check-circle-linear" width={13} />
              Selected
            </>
          ) : (
            "Connect"
          )}
        </Box>
      ) : (
        <SoonTag />
      )}
    </>
  );
  const rowSx = {
    display: "flex",
    alignItems: "center",
    gap: 1.25,
    width: "100%",
    minWidth: 0,
    px: 1,
    py: compact ? 0.5 : 0.75,
    borderRadius: "6px",
  };
  return (
    <Box component="li" aria-label={item.name} sx={{ minWidth: 0 }}>
      {live ? (
        <ButtonBase
          disabled={Boolean(item.disabled)}
          onClick={() => onPick(item)}
          aria-label={`Connect ${item.name}`}
          aria-pressed={selected}
          sx={{
            ...rowSx,
            ...(selected && { bgcolor: "action.hover" }),
            "&:hover": { bgcolor: "action.hover" },
            "&.Mui-focusVisible": focusRing,
            "&.Mui-disabled": { opacity: 0.6 },
          }}
        >
          {body}
        </ButtonBase>
      ) : (
        <Box sx={rowSx}>{body}</Box>
      )}
    </Box>
  );
}
WayRow.propTypes = {
  item: PropTypes.object.isRequired,
  onPick: PropTypes.func.isRequired,
  compact: PropTypes.bool,
  selected: PropTypes.bool,
};

// A bordered group of ways, two to a line, under an optional one-line head.
function WayGroup({
  title,
  line,
  items,
  onPick,
  compact = false,
  selectedId = null,
  children,
}) {
  return (
    <Box sx={PANEL_SX}>
      {title && (
        <Stack
          direction="row"
          alignItems="baseline"
          spacing={1.25}
          sx={{
            px: 2,
            py: 1.125,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexWrap: "wrap",
          }}
        >
          <Typography sx={{ ...T13, fontWeight: 600 }}>{title}</Typography>
          {line && (
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              {line}
            </Typography>
          )}
        </Stack>
      )}
      {children || (
        <Box
          component="ul"
          sx={{
            listStyle: "none",
            m: 0,
            px: 1,
            py: 1,
            display: "grid",
            columnGap: 4,
            gridTemplateColumns: {
              xs: "minmax(0, 1fr)",
              sm: `repeat(${items.length > 1 ? 2 : 1}, minmax(0, 1fr))`,
            },
          }}
        >
          {items.map((it) => (
            <WayRow
              key={it.id}
              item={it}
              onPick={onPick}
              compact={compact}
              selected={it.id === selectedId}
            />
          ))}
        </Box>
      )}
    </Box>
  );
}
WayGroup.propTypes = {
  title: PropTypes.string,
  line: PropTypes.string,
  items: PropTypes.array.isRequired,
  onPick: PropTypes.func.isRequired,
  compact: PropTypes.bool,
  selectedId: PropTypes.string,
  children: PropTypes.node,
};

// "Without a repository": the folder drop zone under its one-line head.
function UploadGroup({ children }) {
  const section = CODE_SECTIONS.find((s) => s.id === "upload");
  return (
    <Box sx={PANEL_SX}>
      <Stack
        direction="row"
        alignItems="baseline"
        spacing={1.25}
        sx={{
          px: 2,
          py: 1.125,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography sx={{ ...T13, fontWeight: 600 }}>
          {section.title}
        </Typography>
        <Typography sx={{ ...T12, color: "text.secondary" }}>
          {section.line}
        </Typography>
      </Stack>
      {children}
    </Box>
  );
}
UploadGroup.propTypes = { children: PropTypes.node };

function SearchBox({ value, onChange, items }) {
  const examples = items
    .slice(0, 2)
    .map((item) => item.name)
    .join(", ");
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{ ...PANEL_SX, borderRadius: "6px", height: 44, px: 1.5 }}
    >
      <Iconify
        icon="solar:magnifer-linear"
        width={14}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <InputBase
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={
          examples
            ? `Search ways to connect: ${examples}`
            : "Search ways to connect"
        }
        inputProps={{ "aria-label": "Search ways to connect" }}
        sx={{ flex: 1, ...T13 }}
      />
    </Stack>
  );
}
SearchBox.propTypes = {
  items: PropTypes.array.isRequired,
  value: PropTypes.string,
  onChange: PropTypes.func.isRequired,
};

/**
 * Connect your agent: search, the design's three tabs and every way in them.
 * `items` narrows the ways (to those for one type of agent); a tab left empty
 * isn't shown, and `channelNote` says why a way is missing. `head` is off
 * where the drawer's header already says what this is, and the MCP link shows
 * only with `onPickMcp`. `aside` sits at the right
 * end of the tabs. `uploadSlot` fills "Without a repository", shown only with one (a node, or
 * `({ item, onPick }) => node`), and `sdkSlot` the rows under "Through our
 * SDK". `selectedId` marks the way whose form is open. This file imports nothing from the Agents page, which uses it.
 */
export default function ConnectSection({
  onPick,
  items: allItems = CATALOG_ITEMS,
  availabilityNote,
  availabilityHint,
  channelNote = null,
  head = true,
  onPickMcp,
  aside = null,
  uploadSlot = null,
  sdkSlot = null,
  selectedId = null,
}) {
  const items = SHOW_UI_ONLY_FLOWS
    ? allItems
    : allItems.filter((it) => !it.setup?.uiOnly);
  const inTab = (id) => items.filter((it) => it.tab === id);
  const tabs = CATALOG_TABS.filter((t) => inTab(t.id).length);
  const [selectedTab, setTab] = useState(null);
  const tab = tabs.some((t) => t.id === selectedTab)
    ? selectedTab
    : tabs[0]?.id;
  const [query, setQuery] = useState("");
  const searching = !!query.trim();
  const matches = searchCatalog(items, query);

  let body;
  if (searching) {
    body = matches.length ? (
      <WayGroup items={matches} onPick={onPick} selectedId={selectedId} />
    ) : (
      <Typography sx={{ ...T13, color: "text.secondary", py: 2 }}>
        No way to connect matches &ldquo;{query.trim()}&rdquo;.
      </Typography>
    );
  } else if (tab === "code") {
    const code = inTab("code");
    const upload = code.find((it) => it.section === "upload");
    body = (
      <Stack spacing={1.25}>
        {CODE_SECTIONS.filter((s) => s.id !== "upload").map((s) => {
          const ofSection = code.filter((it) => it.section === s.id);
          return ofSection.length ? (
            <WayGroup
              key={s.id}
              title={s.title}
              line={s.line}
              items={ofSection}
              onPick={onPick}
              selectedId={selectedId}
              compact={s.id === "sdk"}
            >
              {s.id === "sdk" ? sdkSlot : null}
            </WayGroup>
          ) : null;
        })}
        {upload && uploadSlot && (
          <UploadGroup>
            {typeof uploadSlot === "function"
              ? uploadSlot({ item: upload, onPick })
              : uploadSlot}
          </UploadGroup>
        )}
      </Stack>
    );
  } else {
    body = (
      <WayGroup items={inTab(tab)} onPick={onPick} selectedId={selectedId} />
    );
  }

  return (
    <Box>
      {head && (
        <SectionHead
          title="Connect your agent"
          subtitle="Pick where it runs today. It joins Agents, then you build its environment here."
        />
      )}
      <Stack spacing={1.5}>
        <SearchBox value={query} onChange={setQuery} items={items} />
        {!searching && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={2}
            sx={{ flexWrap: { xs: "wrap", sm: "nowrap" }, rowGap: 1 }}
          >
            <Stack
              direction="row"
              spacing={0.75}
              role="tablist"
              aria-label="Ways to connect"
              sx={{ flex: 1, minWidth: 0 }}
            >
              {tabs.map((t) => {
                const on = tab === t.id;
                return (
                  <ButtonBase
                    key={t.id}
                    role="tab"
                    aria-selected={on}
                    onClick={() => setTab(t.id)}
                    sx={chipSx(on)}
                  >
                    {t.label}{" "}
                    <Box
                      component="span"
                      sx={{ color: "text.secondary", fontWeight: 400 }}
                    >
                      {inTab(t.id).length}
                    </Box>
                  </ButtonBase>
                );
              })}
            </Stack>
            {aside}
          </Stack>
        )}
        {availabilityNote && (
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {availabilityNote}
          </Typography>
        )}
        {availabilityNote && availabilityHint && (
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {availabilityHint}
          </Typography>
        )}
        {channelNote && (
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {channelNote}
          </Typography>
        )}
        {body}
      </Stack>
      {SHOW_UI_ONLY_FLOWS && onPickMcp && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          sx={{ mt: 1.25 }}
        >
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {"Tools on an MCP server? "}
            <ButtonBase onClick={onPickMcp} sx={LINK_SX}>
              Use them as an agent&apos;s world
            </ButtonBase>
          </Typography>
          <UiOnlyFlag />
        </Stack>
      )}
    </Box>
  );
}
ConnectSection.propTypes = {
  availabilityNote: PropTypes.string,
  availabilityHint: PropTypes.string,
  channelNote: PropTypes.string,
  onPick: PropTypes.func.isRequired,
  items: PropTypes.array,
  head: PropTypes.bool,
  onPickMcp: PropTypes.func,
  aside: PropTypes.node,
  uploadSlot: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  sdkSlot: PropTypes.node,
  // The way whose form is open below, marked Selected.
  selectedId: PropTypes.string,
};
