import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { useWatch } from "react-hook-form";
import { palette } from "src/theme/palette";
import CreateScenarioView from "../CreateScenarioView";

const theme = createTheme({ palette: palette("light") });

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  useAgentDefinitions: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    develop: {
      runPrompt: {
        promptExecutions: () => "/model-hub/prompt-executions/",
        getPromptVersions: () => "/model-hub/prompt-history-executions/",
      },
    },
    scenarios: {
      create: "/simulate/scenarios/create/",
      list: "/simulate/scenarios/",
    },
    misc: { uploadFile: "/model-hub/upload-file/" },
  },
}));

vi.mock("src/components/run-tests/common", () => ({
  useAgentDefinitions: (...args) => mocks.useAgentDefinitions(...args),
}));
vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: () => ({
    data: undefined,
    fetchNextPage: vi.fn(),
    isFetchingNextPage: false,
    isFetching: false,
  }),
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/components/FormTextField/FormTextFieldV2", () => ({
  default: ({ control, fieldName, label }) => {
    const value = useWatch({ control, name: fieldName });
    return (
      <input
        aria-label={label || fieldName}
        data-testid={`field-${fieldName}`}
        value={value ?? ""}
        readOnly
      />
    );
  },
}));
vi.mock("src/components/FromSearchSelectField", () => ({
  FormSearchSelectFieldControl: ({ control, fieldName, label }) => {
    const value = useWatch({ control, name: fieldName });
    return (
      <input
        aria-label={label || fieldName}
        data-testid={`select-${fieldName}`}
        value={value ?? ""}
        readOnly
      />
    );
  },
}));
vi.mock("../CategorizedSourceDropdown", () => ({
  default: ({ control, fieldName }) => {
    const value = useWatch({ control, name: fieldName });
    return <input data-testid="source-select" value={value ?? ""} readOnly />;
  },
}));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/components/tabs/tabs", () => ({
  SegmentedTabs: () => null,
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/ModalWrapper/ModalWrapper", () => ({
  default: () => null,
}));
vi.mock("../CreateScenarioHeader", () => ({ default: () => null }));
vi.mock("../WorkflowBuilderOption", () => ({ default: () => null }));
vi.mock("../ImportDatasetOption", () => ({ default: () => null }));
vi.mock("../UploadScriptOption", () => ({ default: () => null }));
vi.mock("../CallChatSOPOption", () => ({ default: () => null }));
vi.mock("../PersonaSection", () => ({ default: () => null }));
vi.mock("../scenario-detail/ColumnSection", () => ({ default: () => null }));
vi.mock("../ResourcesSection", () => ({ default: () => null }));
vi.mock("../CustomInstruction", () => ({ default: () => null }));

const renderView = (initialEntry) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[initialEntry]}>
          <CreateScenarioView />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  mocks.get.mockReset();
  mocks.post.mockReset();
  mocks.get.mockImplementation(async (url) => {
    if (url === "/model-hub/prompt-executions/") {
      return {
        data: {
          results: [{ id: "prompt-1", name: "Support Prompt" }],
          current_page: 1,
          total_pages: 1,
        },
      };
    }
    if (url === "/model-hub/prompt-history-executions/") {
      return {
        data: {
          results: [
            { id: "ver-1", template_version: "v1", isDefault: true },
            { id: "ver-2", template_version: "v2", isDefault: false },
          ],
        },
      };
    }
    return { data: { results: [] } };
  });
  mocks.useAgentDefinitions.mockReturnValue({
    agentDefinitions: [],
    fetchNextPage: vi.fn(),
    isFetchingNextPage: false,
    isLoading: false,
  });
});

describe("CreateScenarioView prompt pre-population", () => {
  it("pre-populates prompt source, requested prompt version, and scenario name from query params", async () => {
    renderView(
      "/dashboard/simulate/scenarios/create?promptTemplateId=prompt-1&promptVersionId=ver-2",
    );

    await waitFor(() => {
      expect(screen.getByTestId("source-select")).toHaveValue("prompt-1");
      expect(screen.getByTestId("select-promptVersionId")).toHaveValue("ver-2");
    });

    await waitFor(() => {
      expect(screen.getByTestId("field-name").value).toMatch(
        /^Support Prompt_.*v1$/,
      );
    });
  });

  it("falls back to the default prompt version when only promptTemplateId is provided in router state", async () => {
    renderView({
      pathname: "/dashboard/simulate/scenarios/create",
      state: { promptTemplateId: "prompt-1" },
    });

    await waitFor(() => {
      expect(screen.getByTestId("source-select")).toHaveValue("prompt-1");
      expect(screen.getByTestId("select-promptVersionId")).toHaveValue("ver-1");
    });
  });
});
