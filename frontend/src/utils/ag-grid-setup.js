// AG Grid set-up: modules, licence and the shared pager label.
//
// Imported by every file that renders an AgGridReact, not by main.jsx, so the
// grid code (~400 KB gzipped) loads with the first grid instead of before the
// first paint. ES modules run this once however many grids import it.
import {
  CellSelectionModule,
  LicenseManager,
  ClipboardModule,
  MasterDetailModule,
  MenuModule,
  RichSelectModule,
  ServerSideRowModelApiModule,
  ServerSideRowModelModule,
  StatusBarModule,
} from "ag-grid-enterprise";
import {
  AllCommunityModule,
  ModuleRegistry,
  provideGlobalGridOptions,
} from "ag-grid-community";
import AgGridLoadingOverlay from "src/components/ag-grid/AgGridLoadingOverlay";
import { AG_GRID_LICENSE_KEY } from "src/config-global";

const enterpriseModules = [
  ServerSideRowModelModule,
  ServerSideRowModelApiModule,
  StatusBarModule,
  MasterDetailModule,
  RichSelectModule,
  MenuModule,
  ClipboardModule,
  CellSelectionModule,
];

// Every build registers the modules its grids use by default, with or without a
// licence key: the server-side grids need ServerSideRowModelModule to render at
// all. Community-only mode is opt-in via VITE_AG_GRID_COMMUNITY_ONLY=true when
// no licence key is configured.
const communityOnly =
  (typeof window !== "undefined" &&
    (window.__FUTURE_AGI_CONFIG__?.VITE_AG_GRID_COMMUNITY_ONLY === "true" ||
      window._env_?.VITE_AG_GRID_COMMUNITY_ONLY === "true")) ||
  import.meta.env?.VITE_AG_GRID_COMMUNITY_ONLY === "true";

ModuleRegistry.registerModules(
  !communityOnly || AG_GRID_LICENSE_KEY
    ? [AllCommunityModule, ...enterpriseModules]
    : [AllCommunityModule],
);

// AG Grid's built-in pager says "Rows per page:", same as DataTablePagination.
// Loading is the product's table skeleton, not AG Grid's "Loading..." popup;
// a grid that sets its own loadingOverlayComponent keeps it. Server-side rows still being fetched keep AG Grid's own loading cell: grids
// such as Users and Tracing put status text in it through getLocaleText.
provideGlobalGridOptions(
  {
    localeText: { pageSizeSelectorLabel: "Rows per page:" },
    loadingOverlayComponent: AgGridLoadingOverlay,
  },
  "deep",
);

if (AG_GRID_LICENSE_KEY) {
  LicenseManager.setLicenseKey(AG_GRID_LICENSE_KEY);
}
