import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { renderMcp } from "../testing/renderMcp";
import SiemExportDrawer from "./SiemExportDrawer";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, ...api } };
});
const BASE = "/agentcc/siem/destinations/";
const row = {
  id: "hec-a",
  name: "Security collector",
  kind: "hec",
  url: "https://sink.example.test/services/collector/event",
  streams: ["audit_events"],
  enabled: false,
  has_secret: true,
  pending_count: 0,
  dead_letter_count: 0,
};
function routes(canManage = true) {
  api.get.mockImplementation(async (url) => ({
    data: {
      result:
        url === BASE
          ? {
              can_manage: canManage,
              export_available: true,
              destinations: [row],
            }
          : { deliveries: [] },
    },
  }));
}
beforeEach(() => {
  Object.values(api).forEach((fn) => fn.mockReset());
});

// D4 shape for a confirm: "<Verb> <thing>?", one consequence sentence, and
// the button named with the same verb.
describe("destination edit confirm (r6b)", () => {
  it("asks 'Save changes to <name>?' in one sentence", async () => {
    routes();
    renderMcp(<SiemExportDrawer open onClose={() => {}} />);
    fireEvent.click(
      await screen.findByRole("button", { name: "Edit Security collector" }),
    );
    const editor = screen.getByRole("dialog", { name: "Edit destination" });
    fireEvent.change(within(editor).getByLabelText("Name"), {
      target: { value: "Renamed collector" },
    });
    fireEvent.click(
      within(editor).getByRole("button", { name: "Save changes" }),
    );
    const confirm = screen.getByRole("dialog", {
      name: "Save changes to Security collector?",
    });
    const id = confirm.getAttribute("aria-describedby");
    const text = document.getElementById(id).textContent.trim();
    expect(text.split(/(?<=[.?!])\s+(?=[A-Z])/)).toHaveLength(1);
    expect(text).not.toMatch(/\?/);
    expect(
      within(confirm).getByRole("button", { name: "Save changes" }),
    ).toBeInTheDocument();
  });
});
