import { describe, expect, it } from "vitest";

import { ModelHubPromptFoldersListResponse } from "src/generated/api-contracts/api.zod";

// Rows as model_hub/serializers/prompt_folder.py::PromptFolderSerializer sends them.
const AT = "2026-12-02T10:00:00+00:00";

// A global sample folder: no organization, workspace, parent folder or creator.
const sampleFolder = {
  id: "5a0c2f1e-3b7d-4c55-9d3e-0c5d0b1f6a10",
  name: "Global sample prompt folder",
  organization: null,
  workspace: null,
  created_at: AT,
  updated_at: AT,
  is_sample: true,
  parent_folder: null,
  created_by: null,
};

const workspaceFolder = {
  id: "6b1d3a2f-4c8e-4d66-8e4f-1d6e1c2a7b21",
  name: "Team prompts",
  organization: "7c2e4b3a-5d9f-4e77-9f5a-2e7f2d3b8c32",
  workspace: "8d3f5c4b-6e0a-4f88-8a6b-3f8a3e4c9d43",
  created_at: AT,
  updated_at: AT,
  is_sample: false,
  parent_folder: null,
  created_by: "Ada Lovelace",
};

describe("prompt folder list contract", () => {
  it("accepts a global sample folder with null owner fields", () => {
    expect(() =>
      ModelHubPromptFoldersListResponse.parse({
        status: true,
        result: [sampleFolder, workspaceFolder],
      }),
    ).not.toThrow();
  });

  it("still rejects a creator that is not a string", () => {
    expect(() =>
      ModelHubPromptFoldersListResponse.parse({
        status: true,
        result: [{ ...workspaceFolder, created_by: 42 }],
      }),
    ).toThrow();
  });
});
