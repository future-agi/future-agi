/* global process */
import React from "react";
import { spawnSync } from "node:child_process";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// Only the transport is mocked: paths go through the real apiPath, which
// refuses one the generated contract does not list.
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));
vi.mock("src/sections/skills/utils/origin", () => ({
  publicApiOrigin: () => ({ origin: "https://api.example.com", error: null }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
// The clipboard takes every copy.
vi.mock("src/utils/copyToClipboard", () => ({
  copyToClipboard: () => Promise.resolve(true),
}));

import axios from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { setTopicsTabOverride } from "../../topicsTabFlag";
import ReleaseMarkerDrawer from "../ReleaseMarkerDrawer";
import { releasesText, useReleaseMarkers } from "../releaseMarkers";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import {
  markerAddedMessage as addedMessage,
  markerPowerShellSnippet,
  markerShellSnippet,
  powerShellQuote,
  shellQuote,
  whyKeys,
} from "../whyApi";

const theme = createTheme({ palette: palette("light") });
// A marker's url that runs script: never a link. Built from parts, so no
// script address is written in the code.
const SCRIPT_URL = ["javascript", "alert(1)"].join(":");

// The two fallback commands, typed here rather than read from the source.
const SHELL_COMMIT_TIME =
  "AT=$(TZ=UTC git show -s --date=format-local:%Y-%m-%dT%H:%M:%SZ --format=%cd HEAD)";
const POWERSHELL_COMMIT_TIME = `$AT = ([datetimeoffset](git show -s --format=%cI HEAD)).UtcDateTime.ToString("yyyy-MM-dd'T'HH:mm:ss'Z'", [Globalization.CultureInfo]::InvariantCulture)`;

// The two CI calls for project p1 in workspace w1, typed out in full.
const SHELL_CALL = [
  "# Set VERSION to the release's name and AT to when it went out.",
  "# For a rollback, also set KIND_NOTE=rollback.",
  `BODY=$(jq -nc --arg project_id 'p1' --arg name "$VERSION" --arg at "$AT" --arg kind_note "\${KIND_NOTE:-}" \\`,
  `  '{project_id: $project_id, name: $name, at: $at} + (if $kind_note == "" then {} else {metadata: {kind_note: $kind_note}} end)')`,
  `printf 'X-Api-Key: %s\\nX-Secret-Key: %s\\n' "$FI_API_KEY" "$FI_SECRET_KEY" |`,
  "  curl -fsS -X POST 'https://api.example.com/tracer/why/markers/' \\",
  "    -H @- \\",
  "    -H 'X-Workspace-Id: w1' \\",
  "    -H 'Content-Type: application/json' \\",
  '    --data-binary "$BODY"',
].join("\n");
const POWERSHELL_BODY =
  "$body = @{ project_id = 'p1'; name = $VERSION; at = $AT } + $(if ($KIND_NOTE) { @{ metadata = @{ kind_note = $KIND_NOTE } } } else { @{} }) | ConvertTo-Json";
const POWERSHELL_CALL = [
  "# Set $VERSION to the release's name and $AT to when it went out.",
  '# For a rollback, also set $KIND_NOTE = "rollback".',
  "$headers = @{",
  '  "X-Api-Key" = $env:FI_API_KEY',
  '  "X-Secret-Key" = $env:FI_SECRET_KEY',
  `  "X-Workspace-Id" = 'w1'`,
  "}",
  POWERSHELL_BODY,
  `Invoke-RestMethod -Method Post -Uri 'https://api.example.com/tracer/why/markers/' -Headers $headers -ContentType "application/json" -Body $body -MaximumRedirection 0 -ErrorAction Stop`,
].join("\n");

// A POSIX shell word made only of single-quoted runs and \' escapes, read
// back as the shell reads it. Anything unquoted (a `$`, a backtick, a
// space) fails the test.
function readShellWord(word) {
  let out = "";
  let i = 0;
  while (i < word.length) {
    if (word[i] === "'") {
      const end = word.indexOf("'", i + 1);
      if (end < 0) throw new Error(`Unclosed quote in ${word}`);
      out += word.slice(i + 1, end);
      i = end + 1;
    } else if (word[i] === "\\" && word[i + 1] === "'") {
      out += "'";
      i += 2;
    } else {
      throw new Error(`Unquoted ${word[i]} in ${word}`);
    }
  }
  return out;
}

// A PowerShell single-quoted string read back: every quote character
// inside it comes as a doubled pair.
const PS_QUOTE = /(['‘’‚‛])\1/g;
function readPowerShellString(word) {
  if (!word.startsWith("'") || !word.endsWith("'")) {
    throw new Error(`Not single-quoted: ${word}`);
  }
  const inner = word.slice(1, -1);
  if (/['‘’‚‛]/.test(inner.replace(PS_QUOTE, ""))) {
    throw new Error(`Lone quote in ${word}`);
  }
  return inner.replace(PS_QUOTE, "$1");
}

// One query client per test, kept across rerenders.
let client;

const drawerTree = ({
  role,
  projectId,
  workspaceId,
  showCi = true,
  onClose = vi.fn(),
  projectName,
  voice = false,
}) => (
  <QueryClientProvider client={client}>
    <ThemeProvider theme={theme}>
      <AuthContext.Provider value={{ authenticated: true, role }}>
        <ReleaseMarkerDrawer
          open
          onClose={onClose}
          projectId={projectId}
          workspaceId={workspaceId}
          showCi={showCi}
          projectName={projectName}
          voice={voice}
        />
      </AuthContext.Provider>
    </ThemeProvider>
  </QueryClientProvider>
);

// The CI call starts open here, as the Agent lane's Connect opens it; the
// first tests open it the way the menu's drawer does.
function renderDrawer(
  role = "Member",
  {
    workspaceId = "w1",
    showCi = true,
    onClose,
    projectName = "Support desk",
    voice = false,
  } = {},
) {
  return render(
    drawerTree({
      role,
      projectId: "p1",
      workspaceId,
      showCi,
      onClose,
      projectName,
      voice,
    }),
  );
}

// The Type picker, named by its label and the lane it shows.
const typePicker = () => screen.getByRole("combobox", { name: /^Type/ });

// The Type picker's options, as a person reads them.
function typeOptions() {
  fireEvent.mouseDown(typePicker());
  return within(screen.getByRole("listbox"))
    .getAllByRole("option")
    .map((option) => option.textContent);
}

// Picks a type, then waits for its menu to close.
async function pickType(name) {
  fireEvent.mouseDown(typePicker());
  fireEvent.click(
    within(screen.getByRole("listbox")).getByRole("option", { name }),
  );
  await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
}

const codeOf = (label) => screen.getByLabelText(label).textContent;

beforeEach(() => {
  client = new QueryClient();
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.post).mockReset();
  vi.mocked(axios.delete).mockReset();
  vi.mocked(enqueueSnackbar).mockReset();
});

afterEach(() => {
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("The release marker drawer", () => {
  it("is titled Mark a change, with the CI call one click away", () => {
    renderDrawer("Member", { showCi: false });
    expect(
      screen.getByRole("dialog", { name: "Mark a change" }),
    ).toBeInTheDocument();
    // Name, time and type first; the CI call is closed.
    expect(screen.getByLabelText("Name")).toBeInTheDocument();
    expect(screen.getByLabelText("Time")).toBeInTheDocument();
    expect(screen.getByLabelText("Type")).toBeInTheDocument();
    expect(screen.queryByLabelText("Shell (curl)")).toBeNull();
    const toggle = screen.getByRole("button", { name: "Send from CI" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(codeOf("Shell (curl)")).toBe(SHELL_CALL);
    expect(
      screen.getByRole("button", { name: "Hide command" }),
    ).toHaveAttribute("aria-expanded", "true");
  });

  // The design's drawer: the project's name under the title, three fields,
  // and Cancel / Add change at the foot.
  it("names the project under the title, with Cancel and Add change at the foot", () => {
    const onClose = vi.fn();
    renderDrawer("Member", { showCi: false, onClose });
    expect(screen.getByTestId("why-marker-project")).toHaveTextContent(
      "Support desk",
    );
    // No sentence in its place.
    expect(screen.queryByText(/A deploy, flag or outage/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Add change" })).toBeDisabled();
  });

  it("offers one type per lane, named as the strip names it", () => {
    renderDrawer("Member", { showCi: false });
    expect(typeOptions()).toEqual([
      "Prompts",
      "Model & provider",
      "Agent versions",
      "Tools & APIs",
      "Knowledge base",
      "Gateway",
      "Evals",
      "Kinds of requests",
    ]);
  });

  it("names a voice project's model lane for its speech models too", () => {
    renderDrawer("Member", { showCi: false, voice: true });
    const options = typeOptions();
    expect(options).toContain("Models & speech");
    expect(options).not.toContain("Model & provider");
  });

  it("asks for versions only for the Agent lane, and sends a lane's kind", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "m2", name: "Shipping FAQ" } },
    });
    renderDrawer("Member", { showCi: false });
    // The Agent lane comes first, with the versions on either side.
    expect(
      screen.getByLabelText("Previous version (optional)"),
    ).toBeInTheDocument();
    await pickType("Tools & APIs");
    expect(screen.queryByLabelText("Previous version (optional)")).toBeNull();
    expect(screen.queryByLabelText("New version (optional)")).toBeNull();
    await pickType("Knowledge base");
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "Shipping FAQ" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add change" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(vi.mocked(axios.post).mock.calls[0][1]).toEqual(
      expect.objectContaining({ name: "Shipping FAQ", kind: "kb" }),
    );
    expect(vi.mocked(axios.post).mock.calls[0][1].metadata).toBeUndefined();
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        'Marker "Shipping FAQ" added to the Knowledge base lane. Explanations re-check it within a minute.',
        { variant: "success" },
      ),
    );
  });

  it("shows the curl and a PowerShell call with key placeholders", () => {
    renderDrawer();
    expect(codeOf("Shell (curl)")).toBe(SHELL_CALL);
    const powershell = codeOf("PowerShell");
    expect(powershell).toBe(POWERSHELL_CALL);
    // A Windows runner has no line continuation with a backslash.
    expect(powershell).not.toContain("\\\n");
  });

  it("names the project's workspace in both calls", () => {
    renderDrawer();
    expect(codeOf("Shell (curl)")).toContain("-H 'X-Workspace-Id: w1' \\");
    expect(codeOf("PowerShell")).toContain(`"X-Workspace-Id" = 'w1'`);
  });

  it("leaves the workspace out while it is not known", () => {
    renderDrawer("Member", { workspaceId: null });
    expect(codeOf("Shell (curl)")).not.toContain("X-Workspace-Id");
    expect(codeOf("PowerShell")).not.toContain("X-Workspace-Id");
  });

  it("shows no key, and reads none: only the changes added so far", () => {
    renderDrawer();
    const text = screen.getByTestId("why-marker-drawer").textContent;
    // Nothing that looks like a key or a secret.
    expect(text).not.toMatch(/[A-Za-z0-9_-]{32,}/);
    // The keys come from the CI's environment, by name, and reach curl on
    // its input: no curl argument names them.
    const shell = codeOf("Shell (curl)");
    expect(shell).toContain('"$FI_API_KEY" "$FI_SECRET_KEY" |');
    const curl = shell.slice(shell.indexOf("curl "));
    expect(curl).toContain("-H @-");
    expect(curl).not.toMatch(/FI_API_KEY|FI_SECRET_KEY/);
    vi.mocked(axios.get).mock.calls.forEach(([url, options]) => {
      expect(url).toBe("/tracer/why/markers/");
      expect(options.params).toEqual({ project_id: "p1", kinds: "all" });
    });
  });

  it("takes the time from the pipeline, with the commit time as a fallback", () => {
    renderDrawer();
    expect(codeOf("Shell: commit time")).toBe(SHELL_COMMIT_TIME);
    expect(codeOf("PowerShell: commit time")).toBe(POWERSHELL_COMMIT_TIME);
    const text = screen.getByTestId("why-marker-drawer").textContent;
    expect(text).toContain("Pass the same AT when a job is retried");
    expect(text).toContain("AT is an ISO-8601 time in UTC");
    expect(text).toContain("GitLab CI: CI_PIPELINE_CREATED_AT");
    expect(text).toContain("GitHub Actions");
    expect(text).toContain("CircleCI");
    expect(text).toContain("Jenkins");
    expect(text).toMatch(/rollback.*kind_note set to "rollback"/);
    expect(text).toContain(
      "Use a system or user API key from Settings, not the tracing ingest key.",
    );
    // The lane's names, as the Checked strip writes them.
    expect(text).toContain("Agent lane (Agent versions)");
  });

  it("says a command was copied", async () => {
    renderDrawer("Member");
    fireEvent.click(
      screen.getByRole("button", { name: "Copy the shell example" }),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Command copied", {
        variant: "success",
      }),
    );
  });

  it("sends a gateway's rule and the share of runs it routes", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "m3", name: "Routing" } },
    });
    renderDrawer("Member", { showCi: false });
    // What the change's row shows for these lanes comes from these values.
    await pickType("Gateway");
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "Routing" },
    });
    fireEvent.change(screen.getByLabelText("Rule (optional)"), {
      target: { value: " Runs over 8k tokens → larger model " },
    });
    fireEvent.change(screen.getByLabelText("Routes (optional)"), {
      target: { value: "46%" },
    });
    expect(screen.queryByLabelText("Document (optional)")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Add change" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(vi.mocked(axios.post).mock.calls[0][1]).toEqual(
      expect.objectContaining({
        kind: "gateway",
        metadata: {
          rule: "Runs over 8k tokens → larger model",
          routed_share: "46%",
        },
      }),
    );
  });

  it("sends a document's name and how often replies found it", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "m4", name: "Refund doc" } },
    });
    renderDrawer("Member", { showCi: false });
    await pickType("Knowledge base");
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "Refund doc" },
    });
    fireEvent.change(screen.getByLabelText("Document (optional)"), {
      target: { value: "refund-policy.md" },
    });
    fireEvent.change(screen.getByLabelText("Found before (optional)"), {
      target: { value: "62%" },
    });
    fireEvent.change(screen.getByLabelText("Found after (optional)"), {
      target: { value: "18%" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add change" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(vi.mocked(axios.post).mock.calls[0][1].metadata).toEqual({
      doc: "refund-policy.md",
      found_before: "62%",
      found_after: "18%",
    });
  });

  it("sends a release's versions when they are given", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "m1", name: "Agent 1.9" } },
    });
    renderDrawer("Member", { showCi: false });
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "Agent 1.9" },
    });
    fireEvent.change(screen.getByLabelText("Previous version (optional)"), {
      target: { value: " 1.8 " },
    });
    fireEvent.change(screen.getByLabelText("New version (optional)"), {
      target: { value: "1.9" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add change" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const body = vi.mocked(axios.post).mock.calls[0][1];
    // A release is the default kind, so none is sent.
    expect(body.kind).toBeUndefined();
    expect(body.metadata).toEqual({ previous: "1.8", current: "1.9" });
  });

  it("lets an editor add a release by hand, then closes", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "m1", name: "v1.4.2" } },
    });
    const onClose = vi.fn();
    renderDrawer("Member", { onClose });
    expect(screen.queryByTestId("why-marker-viewer-reason")).toBeNull();
    const add = screen.getByRole("button", { name: "Add change" });
    // Nothing to add until it has a name.
    expect(add).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "  v1.4.2 " },
    });
    fireEvent.change(screen.getByLabelText("Time"), {
      target: { value: "2026-12-05T10:30" },
    });
    expect(add).toBeEnabled();
    fireEvent.click(add);
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    // The form's time is local; the request carries it as UTC.
    expect(axios.post).toHaveBeenCalledWith("/tracer/why/markers/", {
      project_id: "p1",
      name: "v1.4.2",
      at: new Date("2026-12-05T10:30").toISOString(),
    });
    // A toast says where it shows and that saved explanations re-check it,
    // and the drawer closes, as the design's does.
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        'Marker "v1.4.2" added to the Agent versions lane. Explanations re-check it within a minute.',
        { variant: "success" },
      ),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("names the lane of each kind of change in its toast", () => {
    expect(addedMessage("Shipping FAQ", "kb")).toBe(
      'Marker "Shipping FAQ" added to the Knowledge base lane. Explanations re-check it within a minute.',
    );
    expect(addedMessage("v9", "config")).toContain("Agent versions lane");
    expect(addedMessage("nova-3-medical", "model", true)).toContain(
      "Models & speech lane",
    );
    // Another kind of change has no lane of its own.
    expect(addedMessage("Outage", "other")).toBe(
      'Marker "Outage" added. Explanations re-check it within a minute.',
    );
  });

  it("has the project's release lines read again once a release is added", async () => {
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "m1", name: "v1.4.2" } },
    });
    // A chart's list over its window, and another project's.
    const window = {
      start: "2026-11-18T00:00:00.000Z",
      end: "2026-12-02T00:00:00.000Z",
    };
    const chart = whyKeys.markers("p1", false, window);
    const other = whyKeys.markers("p2", false, window);
    client.setQueryData(chart, []);
    client.setQueryData(other, []);
    renderDrawer("Member");
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "v1.4.2" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add change" }));
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    expect(client.getQueryState(chart).isInvalidated).toBe(true);
    expect(client.getQueryState(other).isInvalidated).toBe(false);
  });

  it("draws a release added here on a chart already showing", async () => {
    setTopicsTabOverride(true);
    setWhyExplainerOverride(true);
    const added = {
      id: "m1",
      project_id: "p1",
      kind: "release",
      name: "v1.4.2",
      at: "2026-11-28T10:00:00+00:00",
    };
    // The chart's list is empty until the release is added. The drawer's
    // own list of changes added reads every kind.
    let chartReads = 0;
    vi.mocked(axios.get).mockImplementation((url, options) => {
      if (options?.params?.kinds === "all") {
        return Promise.resolve({ data: { result: { markers: [] } } });
      }
      chartReads += 1;
      return Promise.resolve({
        data: { result: { markers: chartReads === 1 ? [] : [added] } },
      });
    });
    vi.mocked(axios.post).mockResolvedValue({ data: { result: added } });
    // A chart's release lines, named as its accessible description names
    // them.
    function ChartLines() {
      const releases = useReleaseMarkers("p1", {
        start: "2026-11-18T00:00:00+00:00",
        end: "2026-12-02T00:00:00+00:00",
      });
      return <p data-testid="chart-lines">{releasesText(releases)}</p>;
    }
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <AuthContext.Provider value={{ authenticated: true, role: "Member" }}>
            <ChartLines />
            <ReleaseMarkerDrawer
              open
              onClose={vi.fn()}
              projectId="p1"
              workspaceId="w1"
            />
          </AuthContext.Provider>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(chartReads).toBe(1));
    expect(screen.getByTestId("chart-lines").textContent).toBe("");
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "v1.4.2" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add change" }));
    await waitFor(() =>
      expect(screen.getByTestId("chart-lines")).toHaveTextContent(
        "Releases: v1.4.2 on Nov 28",
      ),
    );
    expect(chartReads).toBe(2);
  });

  // Each change is named by the lane it shows in, as the strip names lanes:
  // a release of any component is the Agent lane's.
  it("lists the changes added, with their lane, day and link, newest first", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        result: {
          markers: [
            {
              id: "m2",
              kind: "kb",
              name: "Shipping FAQ",
              at: "2026-11-29T09:00:00+00:00",
              metadata: { url: "https://example.com/faq" },
            },
            {
              id: "m1",
              kind: "release",
              name: "v1.4.2",
              at: "2026-11-28T10:00:00+00:00",
              // A script address, which must never become a link.
              metadata: { component: "config", url: SCRIPT_URL },
            },
          ],
        },
      },
    });
    renderDrawer("Member");
    const list = await screen.findByTestId("why-recorded-changes");
    const rows = within(list).getAllByTestId("why-recorded-change");
    expect(rows.map((row) => row.textContent)).toEqual([
      "Shipping FAQKnowledge base · Nov 29, 09:00 UTCLink",
      "v1.4.2Agent versions · Nov 28, 10:00 UTC",
    ]);
    // Only an http(s) address is a link, and it opens on its own.
    const link = within(rows[0]).getByRole("link", { name: "Link" });
    expect(link).toHaveAttribute("href", "https://example.com/faq");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(within(rows[1]).queryByRole("link")).toBeNull();
  });

  it("lets an editor remove a change after confirming, and reads the lists again", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        result: {
          markers: [
            {
              id: "m1",
              kind: "release",
              name: "v1.4.2",
              at: "2026-11-28T10:00:00+00:00",
              metadata: {},
            },
          ],
        },
      },
    });
    vi.mocked(axios.delete).mockResolvedValue({
      data: { result: { id: "m1" } },
    });
    const chart = whyKeys.markers("p1", false, null);
    client.setQueryData(chart, []);
    renderDrawer("Member");
    fireEvent.click(
      await screen.findByRole("button", { name: "Remove v1.4.2" }),
    );
    const confirm = await screen.findByRole("dialog", {
      name: "Remove this change?",
    });
    fireEvent.click(within(confirm).getByRole("button", { name: "Remove" }));
    await waitFor(() =>
      expect(axios.delete).toHaveBeenCalledWith("/tracer/why/markers/m1/"),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith('Removed "v1.4.2".', {
        variant: "success",
      }),
    );
    expect(client.getQueryState(chart).isInvalidated).toBe(true);
  });

  it("offers a viewer no way to remove a change", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        result: {
          markers: [
            {
              id: "m1",
              kind: "release",
              name: "v1.4.2",
              at: "2026-11-28T10:00:00+00:00",
              metadata: {},
            },
          ],
        },
      },
    });
    renderDrawer("Viewer");
    await screen.findByTestId("why-recorded-changes");
    expect(screen.queryByRole("button", { name: "Remove v1.4.2" })).toBeNull();
  });

  it("shows a viewer the CI call with the form disabled, and why", () => {
    renderDrawer("Viewer");
    expect(codeOf("Shell (curl)")).toContain("$FI_API_KEY");
    expect(codeOf("PowerShell")).toContain("$env:FI_API_KEY");
    expect(screen.getByTestId("why-marker-viewer-reason")).toHaveTextContent(
      "Viewers can copy the CI call but can't add a release here.",
    );
    expect(screen.getByLabelText("Name")).toBeDisabled();
    expect(screen.getByLabelText("Time")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Add change" })).toBeDisabled();
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("tells a Jenkins replay to carry the first build's AT forward", () => {
    renderDrawer();
    const text = screen.getByTestId("why-marker-drawer").textContent;
    expect(text).toContain(
      "A replay or a restart from a stage is a new build with a new start time, so pass it the first build's AT",
    );
  });

  it("starts another project with an empty form, not the last one's draft", () => {
    const { rerender } = renderDrawer("Member");
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "v1.4.2" },
    });
    expect(screen.getByRole("button", { name: "Add change" })).toBeEnabled();

    rerender(
      drawerTree({ role: "Member", projectId: "p2", workspaceId: "w1" }),
    );
    expect(screen.getByLabelText("Name")).toHaveValue("");
    expect(screen.getByRole("button", { name: "Add change" })).toBeDisabled();
    expect(axios.post).not.toHaveBeenCalled();
  });
});

describe("The CI calls", () => {
  // Configured values with every character the two shells treat specially.
  const odd = {
    baseUrl: "https://api.example.com/fi$HOME/it's`x`\\",
    projectId: "p'$1",
    workspaceId: 'w"$(id)\\‘’',
  };
  const path = `${odd.baseUrl}/tracer/why/markers/`;
  // No known address or workspace.
  const bare = { baseUrl: "", projectId: "p1" };

  it("quotes values so each shell reads them back as written", () => {
    for (const value of [
      "plain",
      "it's",
      'a "quoted" \\back\\ $HOME `id` $(id)',
      "‘curly’ ‚low‛",
      "",
    ]) {
      expect(readShellWord(shellQuote(value))).toBe(value);
      expect(readPowerShellString(powerShellQuote(value))).toBe(value);
    }
  });

  it("sends configured addresses and ids as literal text", () => {
    const shell = markerShellSnippet(odd);
    const url = shell.match(/curl -fsS -X POST (.+) \\$/m)[1];
    const project = shell.match(/--arg project_id (\S+) /)[1];
    const workspace = shell.match(/-H ('X-Workspace-Id: .*) \\$/m)[1];
    expect(readShellWord(url)).toBe(path);
    expect(readShellWord(project)).toBe(odd.projectId);
    expect(readShellWord(workspace)).toBe(`X-Workspace-Id: ${odd.workspaceId}`);

    const powershell = markerPowerShellSnippet(odd);
    expect(
      readPowerShellString(powershell.match(/-Uri ('.*') -Headers/)[1]),
    ).toBe(path);
    expect(
      readPowerShellString(powershell.match(/project_id = ('.*?'); name/)[1]),
    ).toBe(odd.projectId);
    expect(
      readPowerShellString(powershell.match(/"X-Workspace-Id" = (.*)$/m)[1]),
    ).toBe(odd.workspaceId);
  });

  it("hands the release name and time to a JSON encoder, never into JSON text", () => {
    const shell = markerShellSnippet(bare);
    // jq takes VERSION and AT as string arguments and writes the body.
    expect(shell).toContain('--arg name "$VERSION" --arg at "$AT"');
    expect(shell).toContain(
      "'{project_id: $project_id, name: $name, at: $at} + (",
    );
    expect(shell.match(/\$VERSION/g)).toHaveLength(1);
    expect(shell).toContain('--data-binary "$BODY"');

    expect(markerPowerShellSnippet(bare)).toContain(POWERSHELL_BODY);
  });

  it("sends a rollback's kind_note when KIND_NOTE is set, and none without", () => {
    // Only the lines that build the body run. They need sh and jq.
    const lines = markerShellSnippet(bare).split("\n");
    const start = lines.findIndex((line) => line.startsWith("BODY="));
    const script = [...lines.slice(start, start + 2), 'printf %s "$BODY"'].join(
      "\n",
    );
    const at = "2026-12-05T10:30:00Z";
    const body = (extra) =>
      spawnSync("sh", ["-c", script], {
        env: { PATH: process.env.PATH, VERSION: "v2.3", AT: at, ...extra },
        encoding: "utf8",
      });
    const rollback = body({ KIND_NOTE: "rollback" });
    expect(rollback.status).toBe(0);
    expect(JSON.parse(rollback.stdout)).toEqual({
      project_id: "p1",
      name: "v2.3",
      at,
      metadata: { kind_note: "rollback" },
    });
    const plain = body({});
    expect(JSON.parse(plain.stdout)).toEqual({
      project_id: "p1",
      name: "v2.3",
      at,
    });
  });

  it("sends a release name with quotes and backslashes intact", () => {
    // Only the lines that build the body run: no network and no keys. They
    // need sh and jq, as the CI runner has.
    const lines = markerShellSnippet(odd).split("\n");
    const start = lines.findIndex((line) => line.startsWith("BODY="));
    const script = [...lines.slice(start, start + 2), 'printf %s "$BODY"'].join(
      "\n",
    );
    const name = 'v1 "rc" \\ $HOME `id` it\'s';
    const at = "2026-12-05T10:30:00Z";
    const run = spawnSync("sh", ["-c", script], {
      env: { PATH: process.env.PATH, VERSION: name, AT: at },
      encoding: "utf8",
    });
    expect(run.stderr).toBe("");
    expect(run.status).toBe(0);
    expect(JSON.parse(run.stdout)).toEqual({
      project_id: odd.projectId,
      name,
      at,
    });
  });

  it("sends the same release name intact from PowerShell", () => {
    // Only the line that builds the body runs, in PowerShell 7 (pwsh), as
    // the CI runner has. VERSION and AT come in from the environment.
    const line = markerPowerShellSnippet(odd)
      .split("\n")
      .find((text) => text.startsWith("$body = "));
    const script = [
      "$VERSION = $env:VERSION",
      "$AT = $env:AT",
      line,
      "[Console]::Out.Write($body)",
    ].join("\n");
    const name = 'v1 "rc" \\ $HOME `id` $(id) it\'s ‘x’';
    const at = "2026-12-05T10:30:00Z";
    const run = spawnSync(
      "pwsh",
      ["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
      {
        env: {
          PATH: process.env.PATH,
          HOME: process.env.HOME,
          VERSION: name,
          AT: at,
        },
        encoding: "utf8",
        timeout: 25000,
      },
    );
    expect(run.error).toBeUndefined();
    expect(run.status).toBe(0);
    expect(JSON.parse(run.stdout)).toEqual({
      project_id: odd.projectId,
      name,
      at,
    });
  });

  it("names a variable for an API address it doesn't know", () => {
    expect(markerShellSnippet(bare)).toContain(
      'curl -fsS -X POST "${FI_BASE_URL}/tracer/why/markers/" \\',
    );
    expect(markerPowerShellSnippet(bare)).toContain(
      '-Uri "$env:FI_BASE_URL/tracer/why/markers/" -Headers',
    );
  });
});
