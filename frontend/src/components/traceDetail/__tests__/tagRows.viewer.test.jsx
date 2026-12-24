// The tag rows of the trace, voice and chat windows. The server refuses a
// Viewer PATCH /tracer/trace/{id}/tags/ and POST
// /tracer/observation-span/update-tags/: they read the tags only.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import ChatDetailsBar from "src/components/ChatDetailDrawerV2/ChatDetailsBar";
import CallDetailsBar from "src/components/VoiceDetailDrawerV2/CallDetailsBar";
import axios from "src/utils/axios";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import SpanDetailPane from "../SpanDetailPane";

vi.mock("../EvalsTabView", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

// Tags are stored as plain names (older rows) or as { name, color }.
const TAGS = ["billing", { name: "Production", color: "#22C55E" }];
const CALL = { id: "call-1", module: "simulate", trace_id: "trace-1" };
const SPAN = {
  observation_span: {
    id: "span-1",
    trace: "trace-1",
    name: "llm call",
    tags: TAGS,
  },
};

const ROWS = [
  [
    "trace",
    <SpanDetailPane
      key="trace"
      entry={SPAN}
      projectId="project-1"
      onClose={() => {}}
      onAction={() => {}}
    />,
  ],
  ["voice", <CallDetailsBar key="voice" data={{ ...CALL, tags: TAGS }} />],
  ["chat", <ChatDetailsBar key="chat" data={{ ...CALL, tags: TAGS }} />],
];
const REASON =
  "Viewers can't add tags. Ask a workspace admin for Member access.";

const openAs = (role, row) =>
  render(
    <AuthContext.Provider
      value={{ user: {}, authenticated: Boolean(role), role }}
    >
      <QueryClientProvider client={new QueryClient()}>
        {row}
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
const removers = () => document.querySelectorAll("button.tag-actions");
const addTag = () => screen.getByRole("button", { name: "tag" });

describe.each(ROWS)("the tags of the %s window", (_window, row) => {
  let writes;
  beforeEach(() => {
    writes = [
      vi.spyOn(axios, "post").mockResolvedValue({ data: {} }),
      vi.spyOn(axios, "patch").mockResolvedValue({ data: {} }),
    ];
  });
  afterEach(() => writes.forEach((write) => write.mockRestore()));
  const sent = () => writes.flatMap((write) => write.mock.calls);

  it.each(["Viewer", "workspace_viewer", "Operator", "workspace_operator"])(
    "are only read by a %s",
    (role) => {
      openAs(role, row);

      expect(screen.getByText("billing")).toBeInTheDocument();
      expect(removers()).toHaveLength(0);
      // Neither rename (a double click) nor add opens a field.
      fireEvent.doubleClick(screen.getByText("Production"));
      expect(screen.queryByDisplayValue("Production")).toBeNull();
      expect(addTag()).toBeDisabled();
      expect(screen.getByLabelText(REASON)).toBeInTheDocument();
      expect(sent()).toHaveLength(0);
    },
  );

  // Without a role the account is still loading: nothing is held back.
  it.each(["Owner", "Admin", "Member", "workspace_member", undefined])(
    "are added and removed by role %s",
    async (role) => {
      openAs(role, row);

      expect(screen.queryByLabelText(REASON)).toBeNull();
      expect(removers()).toHaveLength(2);
      fireEvent.click(removers()[0]);
      await waitFor(() => expect(sent()).toHaveLength(1));
      expect(sent()[0][1].tags).toEqual([TAGS[1]]);
      fireEvent.click(addTag());
      expect(screen.getByPlaceholderText("tag name")).toBeInTheDocument();
    },
  );
});
