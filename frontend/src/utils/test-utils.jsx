import { render } from "@testing-library/react";
import { BrowserRouter } from "react-router-dom";
import * as ReactQuery from "@tanstack/react-query";
import * as ReactHelmetAsync from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import CssBaseline from "@mui/material/CssBaseline";
import PropTypes from "prop-types";
import { palette } from "src/theme/palette";

const testTheme = createTheme({
  palette: palette("light"),
  spacing: (factor) => `${0.25 * factor}rem`,
});

/**
 * Custom render function that includes common providers
 * This makes testing components that rely on context much easier.
 *
 * QueryClientProvider and HelmetProvider are applied defensively so existing
 * test suites that partially mock `@tanstack/react-query` or
 * `react-helmet-async` (for example mocking only `{ Helmet }`) continue to
 * render without crashing on an undefined provider export.
 */
function safeExport(mod, key) {
  try {
    return mod && Object.prototype.hasOwnProperty.call(mod, key)
      ? mod[key]
      : undefined;
  } catch {
    return undefined;
  }
}

const customRender = (ui, options = {}) => {
  const {
    theme: customTheme = testTheme,
    queryClient: providedQueryClient,
    ...renderOptions
  } = options;

  const QueryClientCtor = safeExport(ReactQuery, "QueryClient");
  const QueryClientProviderComp = safeExport(ReactQuery, "QueryClientProvider");
  const HelmetProviderComp = safeExport(ReactHelmetAsync, "HelmetProvider");

  const queryClient =
    providedQueryClient ||
    (typeof QueryClientCtor === "function"
      ? new QueryClientCtor({
          defaultOptions: {
            queries: { retry: false },
            mutations: { retry: false },
          },
        })
      : null);

  const Wrapper = ({ children }) => {
    let tree = (
      <BrowserRouter useTransitions={false}>
        <ThemeProvider theme={customTheme}>
          <CssBaseline />
          {children}
        </ThemeProvider>
      </BrowserRouter>
    );

    if (queryClient && typeof QueryClientProviderComp === "function") {
      tree = (
        <QueryClientProviderComp client={queryClient}>
          {tree}
        </QueryClientProviderComp>
      );
    }

    if (typeof HelmetProviderComp === "function") {
      tree = <HelmetProviderComp>{tree}</HelmetProviderComp>;
    }

    return tree;
  };

  Wrapper.propTypes = {
    children: PropTypes.node.isRequired,
  };

  return render(ui, { wrapper: Wrapper, ...renderOptions });
};

/**
 * Custom render function for components that need Router with specific routes
 */
const renderWithRouter = (ui, { route = "/", ...options } = {}) => {
  window.history.pushState({}, "Test page", route);
  return customRender(ui, options);
};

/**
 * Mock data factories for common test scenarios
 */
export const mockUser = {
  id: 1,
  name: "John Doe",
  email: "john@example.com",
  avatar: "https://example.com/avatar.jpg",
};

export const mockUsers = [
  mockUser,
  {
    id: 2,
    name: "Jane Smith",
    email: "jane@example.com",
    avatar: "https://example.com/avatar2.jpg",
  },
];

// Export everything from testing library
// eslint-disable-next-line react-refresh/only-export-components
export * from "@testing-library/react";
export { userEvent } from "@testing-library/user-event";

// Override render method
export { customRender as render, renderWithRouter };
