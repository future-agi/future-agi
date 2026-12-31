// The Keys page redesign on sample data: no backend, no login. Nothing in the
// app imports this folder, so none of it reaches the production build.
//
//   ?state=loading | empty | no-results | error | create-error | copy-error
//   ?theme=dark
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { LocalizationProvider } from "@mui/x-date-pickers/LocalizationProvider";
import { AdapterDateFns } from "@mui/x-date-pickers/AdapterDateFns";
import { SettingsProvider } from "src/components/settings/context";
import { SnackbarProvider } from "src/components/snackbar";
import ThemeProvider from "src/theme";
import "src/assets/fonts/fonts.css";
import axios from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import KeysPage from "../KeysPage";
import { NO_FILTERS } from "../keyFilters";
import { createStubAdapter } from "./stubApi";

const query = new URLSearchParams(window.location.search);
const state = query.get("state");

axios.defaults.adapter = createStubAdapter({ state });

localStorage.setItem(
  "settings",
  JSON.stringify({
    themeMode: query.get("theme") === "dark" ? "dark" : "light",
    themeDirection: "ltr",
    themeContrast: "default",
  }),
);

if (state === "copy-error") {
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText: () => Promise.reject(new Error("Copy refused")) },
  });
}

const queryClient = new QueryClient({
  mutationCache: new MutationCache({ onError: handleError }),
  defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
});

createRoot(document.getElementById("root")).render(
  <BrowserRouter>
    <QueryClientProvider client={queryClient}>
      <SettingsProvider>
        <ThemeProvider>
          <SnackbarProvider>
            <LocalizationProvider dateAdapter={AdapterDateFns}>
              <main style={{ height: "100dvh" }}>
                <KeysPage
                  initialFilters={
                    state === "no-results"
                      ? { ...NO_FILTERS, search: "nothing has this name" }
                      : undefined
                  }
                />
              </main>
            </LocalizationProvider>
          </SnackbarProvider>
        </ThemeProvider>
      </SettingsProvider>
    </QueryClientProvider>
  </BrowserRouter>,
);
