import React from "react";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CardActionArea from "@mui/material/CardActionArea";
import Pagination from "@mui/material/Pagination";
import Typography from "@mui/material/Typography";
import { useSearchParams } from "react-router-dom";

import { RouterLink } from "src/routes/components";

import { TIERS, hubPaths } from "./constants";
import { useHubPublishers } from "./api/queries";
import { countIfAny, formatDate } from "./lib/format";
import { showsInstalls, useInstallPath } from "./lib/installs";
import { useListPages } from "./lib/pages";
import { PublisherAvatar } from "./components/EntryCover";
import HubFrame from "./components/HubFrame";
import HubNav from "./components/HubNav";
import { HubEmpty, HubError, HubSkeletonCards } from "./components/HubStates";
import TierBadge from "./components/TierBadge";
import { SortTabsLite } from "./components/SortTabsLite";

// The most one page of the API holds.
const PAGE_SIZE = 60;

// The publishers index (SPEC §7.3): sorted by installs over 30 days,
// filterable by tier. No followers and no activity feed. While nothing can
// install an entry every count is zero, so the page names no installs and the
// server's order falls back to the handle (lib/installs.js). A count shows
// once there is one: a new Hub reads "11 entries · since …", never "0 likes"
// or "— installs".
export default function HubPublishersPage() {
  const installPath = useInstallPath();
  const [search, setSearch] = useSearchParams();
  const tier = search.get("tier") || "";
  const publishers = useHubPublishers({
    tier: tier || undefined,
    sort: "installs",
    page: search.get("page") || undefined,
    page_size: PAGE_SIZE,
  });
  const rows = publishers.data?.results || [];
  const setTier = (value) => {
    const next = new URLSearchParams(search);
    if (value) next.set("tier", value);
    else next.delete("tier");
    next.delete("page");
    setSearch(next, { replace: true });
  };
  const setPage = (value) => {
    const next = new URLSearchParams(search);
    if (value > 1) next.set("page", String(value));
    else next.delete("page");
    setSearch(next, { replace: true });
  };
  const { count, pages, pageNumber, pastEnd } = useListPages({
    query: publishers,
    page: search.get("page"),
    pageSize: PAGE_SIZE,
    onPage: setPage,
  });
  return (
    <HubFrame
      title="Publishers"
      documentTitle="Publishers"
      description={
        installPath
          ? "Who publishes on the Hub, by installs over the last 30 days."
          : "Who publishes on the Hub."
      }
      testId="hub-publishers"
      nav={<HubNav />}
    >
      <SortTabsLite
        value={tier}
        onChange={setTier}
        options={[
          ["", "All"],
          ...Object.entries(TIERS).map(([value, meta]) => [value, meta.label]),
        ]}
      />
      {publishers.isLoading || pastEnd ? (
        <HubSkeletonCards count={4} />
      ) : publishers.isError ? (
        <HubError
          error={publishers.error}
          onRetry={() => publishers.refetch()}
        />
      ) : rows.length === 0 && tier ? (
        <HubEmpty
          title={
            TIERS[tier]
              ? `No publisher is “${TIERS[tier].label}”`
              : "No publisher fits this filter"
          }
          description="The Hub may have others."
          action={
            <Button size="small" variant="outlined" onClick={() => setTier("")}>
              Show all publishers
            </Button>
          }
        />
      ) : rows.length === 0 ? (
        <HubEmpty
          title="No publishers yet"
          description="A publisher appears once a maintainer approves its first entry."
        />
      ) : (
        <>
          {!publishers.isPlaceholderData && (
            <Typography
              typography="s1"
              color="text.secondary"
              data-testid="hub-publishers-count"
            >
              {`${count} publisher${count === 1 ? "" : "s"}`}
            </Typography>
          )}
          <Box
            sx={{
              display: "grid",
              gap: 2,
              gridTemplateColumns: {
                xs: "1fr",
                sm: "repeat(2, minmax(0, 1fr))",
                lg: "repeat(3, minmax(0, 1fr))",
              },
            }}
          >
            {rows.map((p) => (
              <CardActionArea
                key={p.handle}
                component={RouterLink}
                href={hubPaths.publisher(p.handle)}
                data-testid="hub-publisher-row"
                sx={{
                  p: 2,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.paper",
                  display: "flex",
                  flexDirection: "column",
                  alignItems: "stretch",
                  gap: 1.25,
                }}
              >
                <Box
                  sx={{
                    display: "flex",
                    gap: 1.25,
                    alignItems: "center",
                    minWidth: 0,
                  }}
                >
                  <PublisherAvatar publisher={p} size={40} />
                  <Box sx={{ minWidth: 0 }}>
                    <Typography typography="s1" fontWeight={600} noWrap>
                      {p.displayName}
                    </Typography>
                    <Typography typography="s2" color="text.secondary" noWrap>
                      {`@${p.handle}`}
                    </Typography>
                  </Box>
                </Box>
                <Box>
                  <TierBadge
                    tier={p.tier}
                    verifiedAt={p.verifiedAt}
                    entryCount={p.entryCount ?? 0}
                  />
                </Box>
                <Typography typography="s2" color="text.secondary">
                  {[
                    `${p.entryCount} entr${p.entryCount === 1 ? "y" : "ies"}`,
                    countIfAny(p.likes) &&
                      `${countIfAny(p.likes)} like${Number(p.likes) === 1 ? "" : "s"}`,
                    showsInstalls(installPath, p.installs30d) &&
                      countIfAny(p.installs30d) &&
                      `${countIfAny(p.installs30d)} installs (30 days)`,
                    `since ${formatDate(p.firstPublishedAt)}`,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </Typography>
              </CardActionArea>
            ))}
          </Box>
          {pages > 1 && (
            <Box sx={{ display: "flex", justifyContent: "center" }}>
              <Pagination
                count={pages}
                page={pageNumber}
                onChange={(_, next) => setPage(next)}
                size="small"
              />
            </Box>
          )}
        </>
      )}
    </HubFrame>
  );
}
