// AG Grid set-up: modules, licence and the shared pager label.
//
// Imported by every file that renders an AgGridReact, not by main.jsx, so the
// grid code (~400 KB gzipped) loads with the first grid instead of before the
// first paint. ES modules run this once however many grids import it.
//
// Enterprise modules are registered only when an AG Grid licence key is
// configured (VITE_AG_GRID_LICENSE_KEY, read by config-global.js). Without a key
// the grid runs AG Grid Community only, so it shows no trial watermark and
// logs no licence banner; src/components/ag-grid/AgGridReact.jsx gives the
// grids Community stand-ins for the Enterprise features they use.
import {
  CellSelectionModule,
  LicenseManager,
  ClipboardModule,
  MasterDetailModule,
  MenuModule,
  RichSelectModule,
  RowGroupingModule,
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
import { isAgGridEnterpriseEnabled } from "src/utils/ag-grid-license";

// Server-side grids (traces, spans, sessions, users, annotations, Error Feed,
// alerts, knowledge bases, datasets) still render without a key: the wrapper
// runs them on the Community infinite row model. With a key every build
// registers the Enterprise modules below and sets the licence.
const ENTERPRISE_MODULES = [
  ServerSideRowModelModule,
  ServerSideRowModelApiModule,
  StatusBarModule,
  MasterDetailModule,
  RichSelectModule,
  MenuModule,
  ClipboardModule,
  CellSelectionModule,
  // The runs view of a dataset's Experiments tab groups its rows
  // (LeaderboardGrid).
  RowGroupingModule,
];

export const AG_GRID_ENTERPRISE = isAgGridEnterpriseEnabled();

ModuleRegistry.registerModules(
  AG_GRID_ENTERPRISE
    ? [AllCommunityModule, ...ENTERPRISE_MODULES]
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

if (AG_GRID_ENTERPRISE && AG_GRID_LICENSE_KEY) {
  LicenseManager.setLicenseKey(AG_GRID_LICENSE_KEY);
}
