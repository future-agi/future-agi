import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import BuildEnvironmentButton from "../BuildEnvironmentButton";

vi.mock("../BuildEnvironmentDialog", () => ({ default: () => null }));

const button = () => screen.getByRole("button", { name: "Build environment" });

describe("BuildEnvironmentButton", () => {
  it("lets an unlinked agent build without a tracing project", () => {
    render(
      <BuildEnvironmentButton
        agent={{ id: "a1", source: "github", observeProject: null }}
        canEdit
      />,
    );
    expect(button()).toBeEnabled();
  });

  it("disables building when the user cannot edit", () => {
    render(
      <BuildEnvironmentButton
        agent={{ id: "a1", source: "github", observeProject: null }}
        canEdit={false}
      />,
    );
    expect(button()).toBeDisabled();
  });

  it("lets a phone agent build with no tracing project", () => {
    render(
      <BuildEnvironmentButton
        agent={{ id: "a1", source: "phone", observeProject: null }}
        canEdit
      />,
    );
    expect(button()).toBeEnabled();
  });
});
