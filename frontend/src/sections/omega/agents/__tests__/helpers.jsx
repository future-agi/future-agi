/* eslint-disable react-refresh/only-export-components */
import React from "react";
import PropTypes from "prop-types";
import { render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { SnackbarProvider } from "notistack";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import { AgentsApiProvider } from "../api/AgentsApiContext";
import {
  fakeDeployments,
  fakeHosted,
  fakeLocal,
} from "./fixtures/agentRegistry";

function LocationProbe() {
  const location = useLocation();
  return (
    <div data-testid="location">{`${location.pathname}${location.search}`}</div>
  );
}

const theme = createTheme({ palette: palette("light"), typography });

/**
 * Render an agents page under the real route shapes with fake clients
 * (fixtures/agentRegistry.js). Mock the workspace and the Omega session in the
 * test file as the Deployments page tests do (vi.mock of
 * src/contexts/WorkspaceContext).
 */
export function renderAgents(
  element,
  {
    hosted = fakeHosted(),
    local = fakeLocal(),
    deployments = fakeDeployments(),
    route = "/dashboard/deployments/agents",
  } = {},
) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, refetchInterval: false },
      mutations: { retry: false },
    },
  });
  queryClient.setQueryData(CAPABILITIES_QUERY_KEY, {
    data: capabilitiesAnswer({ parts: [] }),
  });
  function Wrapper({ children }) {
    return (
      <HelmetProvider>
        <QueryClientProvider client={queryClient}>
          <ThemeProvider theme={theme}>
            <SnackbarProvider>
              <AgentsApiProvider
                hosted={hosted}
                local={local}
                deployments={deployments}
              >
                <MemoryRouter initialEntries={[route]}>
                  {children}
                  <LocationProbe />
                </MemoryRouter>
              </AgentsApiProvider>
            </SnackbarProvider>
          </ThemeProvider>
        </QueryClientProvider>
      </HelmetProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  const result = render(
    <Routes>
      <Route path="/dashboard/deployments/agents" element={element} />
      <Route
        path="/dashboard/deployments/agents/:source/:id"
        element={element}
      />
      <Route path="*" element={null} />
    </Routes>,
    { wrapper: Wrapper },
  );
  return { ...result, hosted, local, deployments, queryClient };
}
