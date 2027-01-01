import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";

const { detail } = vi.hoisted(() => ({ detail: { data: null } }));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => detail,
}));
vi.mock("../project/useObserveProjectPermissions", () => {
  const permissions = { canEdit: true, canDelete: true };
  return {
    default: () => permissions,
  };
});
vi.mock("./OtlpForwardingSettings", () => ({ default: () => null }));
vi.mock("./DeleteProject", () => ({ default: () => null }));

import ConfigureProject from "./ConfigureProject";

const RULE = { name: "emp", regex: "EMP-[0-9]{6}", replacement: "<EMP>" };

let post;

beforeEach(() => {
  post = vi.spyOn(axios, "post").mockResolvedValue({ data: {} });
});

afterEach(() => {
  post.mockRestore();
});

const openWith = async (settings) => {
  detail.data = {
    id: "proj-1",
    name: "Demo Project",
    sampling_rate: 1,
    sampling_contact_attribute: "",
    pii_redaction_enabled: false,
    pii_redaction_mode: "mask_pii",
    pii_custom_rules: [],
    ...settings,
  };
  render(
    <ConfigureProject
      open
      id="proj-1"
      module="observe"
      refreshGrid={vi.fn()}
      onClose={vi.fn()}
    />,
  );
  const update = screen.getByRole("button", { name: "update-project" });
  await waitFor(() => expect(update).toBeEnabled());
  return update;
};

const savedPayload = async (update) => {
  await waitFor(() => expect(update).toBeEnabled());
  fireEvent.click(update);
  await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
  return post.mock.calls[0][1];
};

const redactionSwitch = () => screen.getByLabelText("Redact PII in new traces");

describe("ConfigureProject redaction settings", () => {
  it("saves the switch without sending unchanged rules", async () => {
    const update = await openWith({ pii_custom_rules: [RULE] });
    fireEvent.click(redactionSwitch());

    const payload = await savedPayload(update);
    expect(payload.pii_redaction_enabled).toBe(true);
    expect(payload).not.toHaveProperty("pii_custom_rules");
  });

  it("sends the rules when one changed", async () => {
    const update = await openWith({ pii_custom_rules: [RULE] });
    fireEvent.change(screen.getByLabelText("Rule 1 replacement"), {
      target: { value: "<ID>" },
    });

    const payload = await savedPayload(update);
    expect(payload.pii_custom_rules).toEqual([
      { ...RULE, replacement: "<ID>" },
    ]);
  });

  it("sends an empty list when the last rule was removed", async () => {
    const update = await openWith({ pii_custom_rules: [RULE] });
    fireEvent.click(screen.getByRole("button", { name: "Remove rule 1" }));

    const payload = await savedPayload(update);
    expect(payload.pii_custom_rules).toEqual([]);
  });

  it("saves the mode that hides inputs and outputs", async () => {
    const update = await openWith({
      pii_redaction_enabled: true,
      pii_redaction_mode: "hide_io",
      pii_custom_rules: [RULE],
    });
    fireEvent.click(redactionSwitch());

    const payload = await savedPayload(update);
    expect(payload.pii_redaction_enabled).toBe(false);
    expect(payload.pii_redaction_mode).toBe("hide_io");
    expect(payload).not.toHaveProperty("pii_custom_rules");
  });
});
