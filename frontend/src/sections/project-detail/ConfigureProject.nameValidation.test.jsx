import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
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
vi.mock("./DeleteProject", () => ({ default: () => null }));

import ConfigureProject from "./ConfigureProject";

const EMPTY_MESSAGE = "Project Name cannot be empty";
const TOO_LONG_MESSAGE = "Project Name must be at most 255 characters";

let post;

beforeEach(() => {
  post = vi.spyOn(axios, "post").mockResolvedValue({ data: {} });
});

afterEach(() => {
  post.mockRestore();
});

// Opens the dialog, waits until the saved settings are valid, then types name.
const renameTo = async (name) => {
  const onClose = vi.fn();
  render(
    <ConfigureProject
      open
      id="proj-1"
      module="observe"
      refreshGrid={vi.fn()}
      onClose={onClose}
    />,
  );
  const update = screen.getByRole("button", { name: "update-project" });
  await waitFor(() => expect(update).toBeEnabled());
  fireEvent.change(screen.getByRole("textbox", { name: "Project Name" }), {
    target: { value: name },
  });
  return { onClose, update };
};

describe("ConfigureProject name validation", () => {
  it.each([
    ["only spaces", "   ", EMPTY_MESSAGE],
    ["256 characters", "a".repeat(256), TOO_LONG_MESSAGE],
  ])("rejects a name of %s without a request", async (_, name, message) => {
    const { update } = await renameTo(name);

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(update).toBeDisabled();

    // Submit the form itself, so the schema and not only the disabled button
    // has to stop the request. Validation is async; let it finish first.
    fireEvent.submit(update.closest("form"));
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(post).not.toHaveBeenCalled();
  });

  it.each([
    ["accepts a name of 255 characters", "a".repeat(255), "a".repeat(255)],
    ["trims spaces around the name", "  My Project  ", "My Project"],
  ])("%s", async (_, name, sentName) => {
    const { onClose, update } = await renameTo(name);

    await waitFor(() => expect(update).toBeEnabled());
    fireEvent.click(update);

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(post).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledWith(
      endpoints.project.updateProject,
      expect.objectContaining({ project_id: "proj-1", name: sentName }),
    );
  });
});
