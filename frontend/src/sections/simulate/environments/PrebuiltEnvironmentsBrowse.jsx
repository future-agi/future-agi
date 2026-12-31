import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { paths } from "src/routes/paths";
import {
  useHarnessCatalogue,
  useRecordCatalogueInterest,
} from "src/api/harness/releases";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import useSimulationAccess from "./hooks/useSimulationAccess";
import CatalogueEntryDrawer from "./catalogue/CatalogueEntryDrawer";
import EnvironmentCatalogueView from "./catalogue/EnvironmentCatalogueView";
import { CATALOGUE_PAGE_SIZE, DEFAULT_SORT } from "./catalogue/catalogueParams";

const HUB_QUERY_PARAM = "hub";
const INTENT_QUERY_PARAM = "intent";
const OFFICIAL_HUB_HANDLE = "futureagi";

const OFFICIAL_SOURCE_KIND = Object.freeze({
  FUTUREAGI: "futureagi",
  PUBLIC_BENCHMARK: "public_benchmark",
});

const OFFICIAL_SOURCE_KINDS = new Set(Object.values(OFFICIAL_SOURCE_KIND));

const OFFICIAL_NAME_OVERRIDES = Object.freeze({
  hr: "hr-operations",
});

const HUB_INTENT = Object.freeze({
  OPEN: "open",
  TRAIN: "train",
  FORK: "fork",
});

const DRAWER_TAB = Object.freeze({
  WORLD: "world",
  START: "start",
  CUSTOMIZE: "customize",
});

const INTENT_TO_DRAWER_TAB = Object.freeze({
  [HUB_INTENT.OPEN]: DRAWER_TAB.WORLD,
  [HUB_INTENT.TRAIN]: DRAWER_TAB.START,
  [HUB_INTENT.FORK]: DRAWER_TAB.CUSTOMIZE,
});

const SEMVER_PART = "(?:0|[1-9][0-9]{0,5})";
const HUB_REF_PATTERN = new RegExp(
  `^@?([a-z][a-z0-9-]{1,38})/([a-z][a-z0-9-]{2,39})(?:@(${SEMVER_PART}\\.${SEMVER_PART}\\.${SEMVER_PART}))?$`,
);
const NON_ALPHANUMERIC_PATTERN = /[^a-z0-9]+/g;
const EDGE_HYPHENS_PATTERN = /^-+|-+$/g;

function parseHubReference(rawReference) {
  if (typeof rawReference !== "string" || !rawReference) return null;
  const match = HUB_REF_PATTERN.exec(rawReference);
  if (!match) return null;
  const [, handle, name, version = null] = match;
  return {
    handle,
    name,
    version,
    canonicalRef: version ? `@${handle}/${name}@${version}` : `@${handle}/${name}`,
  };
}

function drawerTabForIntent(rawIntent) {
  if (typeof rawIntent !== "string") return DRAWER_TAB.WORLD;
  const normalizedIntent = rawIntent.trim().toLowerCase();
  return INTENT_TO_DRAWER_TAB[normalizedIntent] ?? DRAWER_TAB.WORLD;
}

function canonicalOfficialHubName(rawName) {
  if (typeof rawName !== "string") return null;
  const slug = rawName
    .trim()
    .toLowerCase()
    .replace(NON_ALPHANUMERIC_PATTERN, "-")
    .replace(EDGE_HYPHENS_PATTERN, "");
  if (!slug) return null;
  return OFFICIAL_NAME_OVERRIDES[slug] ?? slug;
}

function entryMatchesOfficialHubName(entry, targetHubName) {
  if (!entry || !entry.system || !OFFICIAL_SOURCE_KINDS.has(entry.source_kind)) {
    return false;
  }

  const benchmarkId = entry.release?.benchmark_release?.benchmark_id;
  if (canonicalOfficialHubName(benchmarkId) === targetHubName) {
    return true;
  }

  const releaseName = entry.release?.name;
  if (canonicalOfficialHubName(releaseName) === targetHubName) {
    return true;
  }

  if (typeof entry.entry_key === "string") {
    const separatorIndex = entry.entry_key.indexOf(":");
    const keySlug =
      separatorIndex === -1
        ? entry.entry_key
        : entry.entry_key.slice(separatorIndex + 1);
    if (canonicalOfficialHubName(keySlug) === targetHubName) {
      return true;
    }
  }

  return false;
}

function findOfficialHubEntry(entries, targetHubName) {
  const matches = entries.filter((entry) =>
    entryMatchesOfficialHubName(entry, targetHubName),
  );
  if (matches.length === 0) return null;
  return (
    matches.find(
      (entry) => entry.can_run && !entry.release?.benchmark_release?.is_subset,
    ) ||
    matches.find((entry) => entry.can_run) ||
    matches[0]
  );
}

/**
 * Full T29 Environment Catalogue mounted at `/dashboard/simulate/environments/templates`.
 */
export default function PrebuiltEnvironmentsBrowse() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { canEdit, canUnlockVersion: canPublish } = useSimulationAccess();
  const interestMutation = useRecordCatalogueInterest();

  const rawHub = searchParams.get(HUB_QUERY_PARAM);
  const rawIntent = searchParams.get(INTENT_QUERY_PARAM);
  const parsedHub = useMemo(() => parseHubReference(rawHub), [rawHub]);
  const isOfficialHubRef = parsedHub?.handle === OFFICIAL_HUB_HANDLE;
  const requestedTab = useMemo(
    () => drawerTabForIntent(rawIntent),
    [rawIntent],
  );
  const hubRequestKey = isOfficialHubRef
    ? `${parsedHub.canonicalRef}|${requestedTab}`
    : null;

  const { data: catalogueData } = useHarnessCatalogue(
    { sort: DEFAULT_SORT, page: 1, page_size: CATALOGUE_PAGE_SIZE },
    { enabled: isOfficialHubRef },
  );
  const entries = useMemo(
    () => (Array.isArray(catalogueData?.results) ? catalogueData.results : []),
    [catalogueData],
  );

  const [hubDrawer, setHubDrawer] = useState(null);
  const [requestingKey, setRequestingKey] = useState(null);
  const handledRequestKeyRef = useRef(null);

  useEffect(() => {
    if (!hubRequestKey || !parsedHub) {
      handledRequestKeyRef.current = null;
      setHubDrawer(null);
      return;
    }
    if (!catalogueData) return;
    if (handledRequestKeyRef.current === hubRequestKey) return;

    handledRequestKeyRef.current = hubRequestKey;
    const matchedEntry = findOfficialHubEntry(entries, parsedHub.name);
    if (matchedEntry) {
      setHubDrawer({
        entryKey: matchedEntry.entry_key,
        tab: requestedTab,
        fallbackEntry: matchedEntry,
      });
    } else {
      setHubDrawer(null);
    }
  }, [catalogueData, entries, hubRequestKey, parsedHub, requestedTab]);

  const handleCloseHubDrawer = useCallback(() => {
    setHubDrawer(null);
    setSearchParams(
      (current) => {
        if (
          !current.has(HUB_QUERY_PARAM) &&
          !current.has(INTENT_QUERY_PARAM)
        ) {
          return current;
        }
        const next = new URLSearchParams(current);
        next.delete(HUB_QUERY_PARAM);
        next.delete(INTENT_QUERY_PARAM);
        return next;
      },
      { replace: true },
    );
  }, [setSearchParams]);

  const handleRequestInterest = useCallback(
    async (entryKey) => {
      if (!canEdit || !entryKey) return;
      setRequestingKey(entryKey);
      try {
        await interestMutation.mutateAsync({ entry_key: entryKey });
      } catch (requestError) {
        enqueueSnackbar(errorMessage(requestError), { variant: "error" });
      } finally {
        setRequestingKey((current) => (current === entryKey ? null : current));
      }
    },
    [canEdit, interestMutation],
  );

  const selectedHubEntry = useMemo(() => {
    if (!hubDrawer) return null;
    return (
      entries.find((entry) => entry.entry_key === hubDrawer.entryKey) ||
      hubDrawer.fallbackEntry ||
      null
    );
  }, [entries, hubDrawer]);

  return (
    <>
      <EnvironmentCatalogueView
        onBack={() => navigate(paths.dashboard.simulate.environments.root)}
      />
      <CatalogueEntryDrawer
        entry={selectedHubEntry}
        initialTab={hubDrawer?.tab || DRAWER_TAB.WORLD}
        onClose={handleCloseHubDrawer}
        onRequestInterest={handleRequestInterest}
        requestingKey={requestingKey}
        canEdit={canEdit}
        canPublish={canPublish}
      />
    </>
  );
}
