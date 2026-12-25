import React, { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { render } from "src/utils/test-utils";

vi.mock("react-router", () => {
  const navigate = vi.fn();
  return {
    useNavigate: () => navigate,
  };
});
vi.mock("src/api/project/project-detail", () => {
  const projectDetailResult = {
    data: {
      id: "proj-1",
      name: "Demo Project",
      sampling_rate: 1,
      sampling_contact_attribute: "",
      pii_redaction_enabled: false,
      pii_redaction_mode: "mask_pii",
      pii_custom_rules: [],
    },
  };
  return {
    useGetProjectDetails: () => projectDetailResult,
  };
});
vi.mock("../project/useObserveProjectPermissions", () => {
  const permissions = { canEdit: true, canDelete: true };
  return {
    default: () => permissions,
  };
});
vi.mock("./CustomPiiRulesField", () => ({ default: () => null }));
vi.mock("./OtlpForwardingSettings", () => ({ default: () => null }));
vi.mock("./DeleteProject", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ open, onClose }) =>
    open ? (
      <div data-testid="delete-project-dialog">
        <button type="button" onClick={onClose}>
          Cancel delete
        </button>
      </div>
    ) : null,
}));

import ConfigureProject from "./ConfigureProject";

// eslint-disable-next-line react/prop-types
function UnmountingParent({ onParentClose }) {
  const [projectId, setProjectId] = useState("proj-1");
  return projectId ? (
    <ConfigureProject
      open
      id={projectId}
      module="observe"
      refreshGrid={vi.fn()}
      onClose={() => {
        onParentClose();
        setProjectId(null);
      }}
    />
  ) : (
    <div data-testid="unmounted" />
  );
}

describe("ConfigureProject delete confirmation flow", () => {
  it("keeps DeleteProject mounted when parent unmounts ConfigureProject on close", () => {
    const onParentClose = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <UnmountingParent onParentClose={onParentClose} />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "delete-project" }));

    expect(onParentClose).not.toHaveBeenCalled();
    expect(screen.getByTestId("delete-project-dialog")).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Cancel delete", hidden: true }),
    );

    expect(onParentClose).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("unmounted")).toBeInTheDocument();
  });
});
