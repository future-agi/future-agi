import { act, render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { createMemoryRouter, RouterProvider } from "react-router-dom";

import { paths } from "src/routes/paths";
import HookPage from "./HookPage";

const { environments } = paths.dashboard.simulate;

export const ENV_ID = "11111111-1111-4111-8111-111111111111";
export const OTHER_ENV_ID = "22222222-2222-4222-8222-222222222222";
export const ELSEWHERE = "/dashboard/elsewhere";

/**
 * Runs a hook inside the environment page's own route, so that moving to
 * another environment changes its id and moving anywhere else unmounts it.
 */
export function renderInPage<Result>(
  useSubject: (envId: string) => Result,
  { search = "" } = {},
) {
  const results: Result[] = [];
  const screen = {
    get current() {
      return results[results.length - 1];
    },
  };
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const router = createMemoryRouter(
    [
      {
        path: environments.detail(":envId"),
        element: (
          <HookPage
            useSubject={useSubject}
            onRender={(result) => {
              results.push(result);
            }}
          />
        ),
      },
      { path: "*", element: null },
    ],
    { initialEntries: [`${environments.detail(ENV_ID)}${search}`] },
  );
  render(
    <QueryClientProvider client={queryClient}>
      <SnackbarProvider>
        <RouterProvider router={router} />
      </SnackbarProvider>
    </QueryClientProvider>,
  );
  return {
    screen,
    queryClient,
    router,
    goTo: (path: string) => act(() => router.navigate(path)),
    address: () =>
      `${router.state.location.pathname}${router.state.location.search}`,
  };
}
