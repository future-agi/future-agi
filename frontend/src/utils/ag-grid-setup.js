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

// Register Enterprise modules unless Community-only mode is explicitly requested
// via VITE_AG_GRID_COMMUNITY_ONLY=true (the 36 serverSide rowModelType grids
// require ServerSideRowModelModule to avoid AG Grid error #200 until migrated).
const communityOnly =
  (typeof window !== "undefined" &&
    window._env_?.VITE_AG_GRID_COMMUNITY_ONLY === "true") ||
  import.meta.env?.VITE_AG_GRID_COMMUNITY_ONLY === "true";

ModuleRegistry.registerModules(
  !communityOnly || AG_GRID_LICENSE_KEY
    ? [AllCommunityModule, ...enterpriseModules]
    : [AllCommunityModule],
);

// AG Grid's built-in pager says "Rows per page:", same as DataTablePagination,
// and failed server-side row stubs default to "ERR" unless loadingError is
// overridden. Loading is the product's table skeleton, not AG Grid's
// "Loading..." popup; a grid that sets its own loadingOverlayComponent keeps
// it. Server-side rows still being fetched keep AG Grid's own loading cell:
// grids such as Users and Tracing can still override status text through
// getLocaleText.
provideGlobalGridOptions(
  {
    localeText: {
      pageSizeSelectorLabel: "Rows per page:",
      loadingError: "Unable to load rows",
    },
    loadingOverlayComponent: AgGridLoadingOverlay,
  },
  "deep",
);

if (AG_GRID_LICENSE_KEY) {
  LicenseManager.setLicenseKey(AG_GRID_LICENSE_KEY);
}
