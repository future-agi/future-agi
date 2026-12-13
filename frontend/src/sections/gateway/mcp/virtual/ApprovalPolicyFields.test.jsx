import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ApprovalPolicyFields from "./ApprovalPolicyFields";
import { approvalPatch, classifyToolApproval } from "./approvalPolicy";

describe("Virtual MCP approval policy classification and preview", () => {
  const writePolicy = { require: "write" };
  const destructivePolicy = { require: "destructive" };

  it("accepts write policy in approvalPatch", () => {
    expect(
      approvalPatch({
        require: "write",
        tools: "",
        validity: "once",
        ttl: "300",
      }),
    ).toEqual({
      require: "write",
      tools: [],
      validity: "once",
      ttl_seconds: 300,
    });
  });

  it("allows readOnlyHint tools only on trusted_annotations servers under write policy", () => {
    const trustedRead = classifyToolApproval({
      policy: writePolicy,
      tool: {
        fullName: "aws/aws___list_regions",
        annotations: { readOnlyHint: true, destructiveHint: false },
      },
      serverTrustedAnnotations: true,
    });
    expect(trustedRead.requiresApproval).toBe(false);
    expect(trustedRead.classification).toBe("read");

    const unreviewedRead = classifyToolApproval({
      policy: writePolicy,
      tool: {
        fullName: "aws/aws___list_regions",
        annotations: { readOnlyHint: true, destructiveHint: false },
      },
      serverTrustedAnnotations: false,
    });
    expect(unreviewedRead.requiresApproval).toBe(true);
    expect(unreviewedRead.classification).toBe("unreviewed_read");
  });

  it("requires approval for write and destructive tools even on trusted servers", () => {
    const writeTool = classifyToolApproval({
      policy: writePolicy,
      tool: {
        fullName: "gh/create_issue",
        annotations: { readOnlyHint: false, destructiveHint: false },
      },
      serverTrustedAnnotations: true,
    });
    expect(writeTool.requiresApproval).toBe(true);
    expect(writeTool.classification).toBe("write");

    const destructiveTool = classifyToolApproval({
      policy: destructivePolicy,
      tool: {
        fullName: "gh/delete_repo",
        annotations: { readOnlyHint: false, destructiveHint: true },
      },
      serverTrustedAnnotations: true,
    });
    expect(destructiveTool.requiresApproval).toBe(true);
    expect(destructiveTool.classification).toBe("destructive");
  });

  it("discloses unreviewed-server behavior and previews per-tool decisions before save", () => {
    render(
      <ApprovalPolicyFields
        policy={{ require: "write", validity: "once", ttl_seconds: 300 }}
        onChange={vi.fn()}
        toolsPreview={[
          {
            fullName: "aws/list_regions",
            annotations: { readOnlyHint: true, destructiveHint: false },
            serverTrustedAnnotations: false,
          },
          {
            fullName: "docs/search",
            annotations: { readOnlyHint: true, destructiveHint: false },
            serverTrustedAnnotations: true,
          },
          {
            fullName: "gh/create_issue",
            annotations: { readOnlyHint: false, destructiveHint: false },
            serverTrustedAnnotations: true,
          },
        ]}
      />,
    );

    expect(
      screen.getByText(/Tools on unreviewed servers.*will also wait for approval/i),
    ).toBeInTheDocument();
    const preview = screen.getByTestId("approval-policy-preview");
    expect(preview).toHaveTextContent("aws/list_regions");
    expect(preview).toHaveTextContent("Needs approval (unreviewed server)");
    expect(preview).toHaveTextContent("docs/search");
    expect(preview).toHaveTextContent("Read-only (no approval)");
    expect(preview).toHaveTextContent("gh/create_issue");
    expect(preview).toHaveTextContent("Needs approval (write)");
  });
});
