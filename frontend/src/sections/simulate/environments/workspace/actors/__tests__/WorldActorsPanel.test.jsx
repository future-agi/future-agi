import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  act,
  within,
} from "src/utils/test-utils";
import { ACTORS_COPY } from "../actors.constants";
import { CLEAN, cast, typedActor } from "./castFixtures";

// A label as typed, with or without the star a required field shows.
const starred = (text) =>
  new RegExp(`^${text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}( \\*)?$`);

const mutate = vi.fn();
const acceptMutate = vi.fn();
const roleMutate = vi.fn();
const resetEdit = vi.fn();
const refetch = vi.fn();
let editState;
let actorsData;
let actorsState;
// The form check's answer per step; undefined is still being asked.
let answer;
let asked;
// Save tests use the real hooks over a mocked axios; the rest use these stand-ins.
let realHooks = false;
let viewState;

let envDetail;
let detailAsked;

vi.mock("@tanstack/react-query", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    useQuery: (options, ...rest) => {
      if (options?.queryKey?.[0] !== "harness-environment")
        return real.useQuery(options, ...rest);
      [, detailAsked] = options.queryKey;
      return { data: envDetail };
    },
  };
});

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

vi.mock("src/api/simulate-environments/versions", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    useActors: (...args) =>
      realHooks
        ? real.useActors(...args)
        : { data: actorsData, refetch, ...actorsState },
    useEditActor: (...args) =>
      realHooks
        ? real.useEditActor(...args)
        : { mutate, reset: resetEdit, ...editState },
    useActorCheck: (...args) => {
      if (realHooks) return real.useActorCheck(...args);
      [, asked] = args;
      return {
        verdict: asked && answer ? answer : null,
        pending: Boolean(asked) && !answer,
        isError: false,
        error: null,
        retry: vi.fn(),
      };
    },
    useSetActorLimits: (...args) =>
      realHooks
        ? real.useSetActorLimits(...args)
        : { mutate: vi.fn(), reset: vi.fn() },
    useAcceptUnresolved: (...args) =>
      realHooks
        ? real.useAcceptUnresolved(...args)
        : { mutate: acceptMutate, reset: vi.fn(), isPending: false },
    useSetFileRole: (...args) =>
      realHooks
        ? real.useSetFileRole(...args)
        : { mutate: roleMutate, reset: vi.fn(), isPending: false },
    useUploadEnvironmentFile: (...args) =>
      realHooks
        ? real.useUploadEnvironmentFile(...args)
        : { mutateAsync: vi.fn(), reset: vi.fn() },
    useActorView: () =>
      viewState ?? {
        data: {
          sees: [
            {
              input: "actor.goal",
              value: "Approve fast",
              text: "Approve fast",
            },
            {
              input: "actor.constraints",
              value: {
                may_agree: [],
                private: [],
                escalate_when: [],
                stop_when: [],
              },
              text: "",
            },
            {
              input: "actor.knowledge",
              value: [{ kind: "facts", text: "The limit is 25%" }],
              text: "The limit is 25%",
            },
            {
              input: "actor.behaviour",
              value: { response_timing: { kind: "delayed", seconds: 5 } },
              text: "Answers after 5 s",
            },
          ],
          never_sees: {
            scenario_fields: ["solution", "sub_goals"],
            files: ["sub_goals.json"],
            other_actors: [],
            grader: ["solution", "sub goals"],
            others: [{ fields: ["goal", "prompt"], count: 3 }],
          },
        },
      },
  };
});

const access = { canEdit: true, canRun: true };
vi.mock("../../../hooks/useSimulationAccess", () => ({
  default: () => access,
}));

const { default: axios } = await import("src/utils/axios");
const { actorsKey } = await import("src/api/simulate-environments/versions");
const { default: WorldActorsPanel } = await import("../WorldActorsPanel");

// A world with one record collection, so "Once a record exists" can be picked.
const WITH_RECORDS = {
  files: [],
  records: [{ store: "crm", collection: "approvals" }],
};

const MANAGER = typedActor({
  id: "manager",
  name: "Priya Raman",
  role: "sales manager",
  goal: "Approve only discounts she can justify",
  permitted_actions: ["crm.approve_discount"],
});

const choose = (label, option) => {
  fireEvent.mouseDown(screen.getByRole("button", { name: starred(label) }));
  fireEvent.click(screen.getByRole("option", { name: option }));
};
// Picks how they come in, one of the trigger kinds the chosen way of joining runs.
const comeIn = (way) => choose("Comes in", way);
// Picks how they take part.
const takePart = (way) =>
  fireEvent.click(screen.getByRole("radio", { name: way }));
// Adds one fact to what they know, as typed in place.
const addFact = (text) => {
  fireEvent.click(screen.getByRole("button", { name: "Fact" }));
  const input = screen.getByRole("textbox", { name: "New fact" });
  fireEvent.change(input, { target: { value: text } });
  fireEvent.keyDown(input, { key: "Enter" });
};
// The fold of what most actors leave empty.
const MORE = ACTORS_COPY.worldActors.form.advanced;
const addActor = () =>
  fireEvent.click(screen.getByRole("button", { name: "Add actor" }));
// Lets a fold's close transition finish before asserting what is visible.
const settle = () => act(() => new Promise((done) => setTimeout(done, 500)));
const saveButton = () => screen.getByRole("button", { name: "Save to draft" });
const sent = (call = 0) => mutate.mock.calls[call][0];
// Save is always on; a click while something blocks it sends nothing.
const refusesSave = () => {
  const before = mutate.mock.calls.length;
  fireEvent.click(saveButton());
  expect(mutate.mock.calls.length).toBe(before);
};

describe("WorldActorsPanel saving against the real hooks", () => {
  const DRAFT_CHANGED = {
    error: "draft_changed",
    message: "the actors were edited elsewhere since you read them",
    statusCode: 409,
  };
  const OPENED = cast([MANAGER]);
  const save = vi.fn();
  const upload = vi.fn();
  const VALIDATION =
    "/simulate/api/harness-environments/env-1/actor-validation/";
  const body = (call) => save.mock.calls[call][0];
  let client;

  const openEdit = async () => {
    render(
      <QueryClientProvider client={client}>
        <WorldActorsPanel envId="env-1" />
      </QueryClientProvider>,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Edit Priya Raman" }),
    );
    fireEvent.change(screen.getByLabelText(starred("Role (optional)")), {
      target: { value: "regional manager" },
    });
    // The server's check of exactly this edit has been asked and answered.
    await waitFor(
      () =>
        expect(
          axios.post.mock.calls.some(
            ([url, body]) =>
              url === VALIDATION && body?.changes?.role === "regional manager",
          ),
        ).toBe(true),
      { timeout: 5000 },
    );
    await waitFor(() =>
      expect(within(saveButton()).queryByRole("progressbar")).toBeNull(),
    );
  };

  beforeEach(() => {
    realHooks = true;
    client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    axios.get.mockReset();
    axios.put.mockReset();
    axios.post.mockReset();
    save.mockReset();
    upload.mockReset();
    axios.get.mockResolvedValue({ data: OPENED });
    axios.put.mockImplementation((_url, sentBody) => save(sentBody));
    axios.post.mockImplementation((url, sentBody) =>
      url === VALIDATION ? Promise.resolve({ data: CLEAN }) : upload(sentBody),
    );
    return () => {
      realHooks = false;
    };
  });

  it("asks the server to check the edit, without writing, before Save is offered", async () => {
    await openEdit();
    const check = axios.post.mock.calls
      .filter(([url]) => url === VALIDATION)
      .at(-1);
    expect(check[1]).toEqual({
      op: "replace",
      actor_id: "manager",
      changes: { role: "regional manager" },
    });
    expect(save).not.toHaveBeenCalled();
  });

  it("sends the revision the form opened at, then saves the same changes at the fresh revision", async () => {
    const elsewhere = cast(
      [{ ...MANAGER, goal: "Approve only large discounts" }],
      { revision: 4 },
    );
    await openEdit();
    // A window-focus refetch moves the cast under the open form.
    axios.get.mockResolvedValue({ data: elsewhere });
    await client.invalidateQueries({ queryKey: actorsKey("env-1") });
    await screen.findByText(/Pushes for: Approve only large discounts/);
    save.mockRejectedValueOnce(DRAFT_CHANGED);

    fireEvent.click(saveButton());
    await screen.findByText(/changed elsewhere/);
    expect(body(0)).toEqual({
      changes: { role: "regional manager" },
      expected_revision: 3,
    });
    expect(screen.getByLabelText(starred("Role (optional)"))).toHaveValue(
      "regional manager",
    );

    save.mockResolvedValueOnce({ data: elsewhere });
    fireEvent.click(saveButton());
    await waitFor(() => expect(screen.queryByText("Save to draft")).toBeNull());
    // Only the edited field goes.
    expect(body(1)).toEqual({
      changes: { role: "regional manager" },
      expected_revision: 4,
    });
  });

  it("asks the server about a form as soon as it opens, before anything is typed", async () => {
    render(
      <QueryClientProvider client={client}>
        <WorldActorsPanel envId="env-1" />
      </QueryClientProvider>,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Edit Priya Raman" }),
    );
    await waitFor(
      () =>
        expect(
          axios.post.mock.calls.find(([url]) => url === VALIDATION)?.[1],
        ).toEqual({ op: "replace", actor_id: "manager", changes: {} }),
      { timeout: 5000 },
    );
  });

  it("says when the check failed, keeps Save off, and asks again on Try again", async () => {
    let refuse = true;
    axios.post.mockImplementation((url, sentBody) =>
      url !== VALIDATION
        ? upload(sentBody)
        : refuse
          ? Promise.reject({
              statusCode: 400,
              error: "actor_check_refused",
              message: "The check was refused",
            })
          : Promise.resolve({ data: CLEAN }),
    );
    render(
      <QueryClientProvider client={client}>
        <WorldActorsPanel envId="env-1" />
      </QueryClientProvider>,
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Edit Priya Raman" }),
    );
    fireEvent.change(screen.getByLabelText(starred("Role (optional)")), {
      target: { value: "regional manager" },
    });
    expect(
      await screen.findByText("The check was refused", {}, { timeout: 5000 }),
    ).toBeInTheDocument();
    // Save stays on, but a click with no answer from the check saves nothing.
    fireEvent.click(saveButton());
    expect(save).not.toHaveBeenCalled();
    expect(screen.queryByText("Checking…")).toBeNull();
    refuse = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(
      () => expect(screen.queryByText("The check was refused")).toBeNull(),
      { timeout: 5000 },
    );
  });

  it("asks again when the cast is read again under an open form", async () => {
    await openEdit();
    const before = axios.post.mock.calls.filter(
      ([url]) => url === VALIDATION,
    ).length;
    await client.invalidateQueries({ queryKey: actorsKey("env-1") });
    await waitFor(() =>
      expect(
        axios.post.mock.calls.filter(([url]) => url === VALIDATION).length,
      ).toBeGreaterThan(before),
    );
  });

  it("sends one save for a double click, so the second click is never refused as someone else's edit", async () => {
    await openEdit();
    let answer;
    save.mockImplementation(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    fireEvent.click(saveButton());
    fireEvent.click(saveButton());
    await waitFor(() => expect(save).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 20));
    answer({ data: cast([MANAGER], { revision: 4 }) });
    await waitFor(() => expect(screen.queryByText("Save to draft")).toBeNull());
    expect(save).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/changed elsewhere/)).toBeNull();
  });

  it("picks a document uploaded from the open form by where the server stored it, and saves at the upload's revision", async () => {
    const uploaded = cast([MANAGER], {
      revision: 4,
      knowledge_sources: { files: ["knowledge/policy-2.md"], records: [] },
      uploaded_path: "knowledge/policy-2.md",
    });
    upload.mockResolvedValueOnce({ data: uploaded });
    await openEdit();
    const picker = document.querySelector('input[type="file"]');
    fireEvent.change(picker, {
      target: {
        files: [new File(["# Policy"], "policy.md", { type: "text/markdown" })],
      },
    });
    await waitFor(() => expect(upload).toHaveBeenCalledTimes(1));
    // Sent at the revision the form shows.
    expect(upload.mock.calls[0][0].get("expected_revision")).toBe("3");
    await screen.findByText("knowledge/policy-2.md");
    await waitFor(() => expect(saveButton()).toBeEnabled(), {
      timeout: 5000,
    });
    save.mockResolvedValueOnce({ data: uploaded });
    fireEvent.click(saveButton());
    await waitFor(() => expect(screen.queryByText("Save to draft")).toBeNull());
    expect(save).toHaveBeenCalledTimes(1);
    expect(body(0)).toEqual({
      changes: { role: "regional manager", files: ["knowledge/policy-2.md"] },
      expected_revision: 4,
    });
  });

  it.each([
    [
      {
        error: "upload_invalid",
        message: "notes.pdf: the format is one of .md, .txt, .json, .csv",
        statusCode: 400,
      },
      "notes.pdf: the format is one of .md, .txt, .json, .csv",
    ],
    [{ message: "Network Error" }, "The document could not be uploaded"],
  ])(
    "says why an upload was refused in the platform's words, never a transport message",
    async (failure, shown) => {
      upload.mockRejectedValueOnce(failure);
      await openEdit();
      fireEvent.change(document.querySelector('input[type="file"]'), {
        target: { files: [new File(["x"], "notes.pdf")] },
      });
      expect(await screen.findByText(shown)).toBeInTheDocument();
    },
  );

  it("moves the form onto the fresh record when an upload finds the draft moved, and uploads at its revision", async () => {
    await openEdit();
    const elsewhere = cast(
      [{ ...MANAGER, goal: "Approve only large discounts" }],
      { revision: 5 },
    );
    upload.mockRejectedValueOnce(DRAFT_CHANGED);
    axios.get.mockResolvedValue({ data: elsewhere });
    const file = () =>
      new File(["# Policy"], "policy.md", { type: "text/markdown" });
    fireEvent.change(document.querySelector('input[type="file"]'), {
      target: { files: [file()] },
    });
    await screen.findByText(/changed elsewhere while you were editing/);
    await screen.findByText(/Pushes for: Approve only large discounts/);
    // What was typed stays.
    expect(screen.getByLabelText(starred("Role (optional)"))).toHaveValue(
      "regional manager",
    );
    upload.mockResolvedValueOnce({
      data: cast([{ ...MANAGER, goal: "Approve only large discounts" }], {
        revision: 6,
        knowledge_sources: { files: ["knowledge/policy.md"], records: [] },
        uploaded_path: "knowledge/policy.md",
      }),
    });
    fireEvent.change(document.querySelector('input[type="file"]'), {
      target: { files: [file()] },
    });
    await waitFor(() => expect(upload).toHaveBeenCalledTimes(2));
    expect(upload.mock.calls[1][0].get("expected_revision")).toBe("5");
    await screen.findByText("knowledge/policy.md");
    await waitFor(() => expect(saveButton()).toBeEnabled(), {
      timeout: 5000,
    });
    save.mockResolvedValueOnce({ data: cast([MANAGER], { revision: 7 }) });
    fireEvent.click(saveButton());
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(body(0).expected_revision).toBe(6);
  });

  it("names who reads a file of the same name and keeps the form's files as they were", async () => {
    upload.mockRejectedValueOnce({
      error: "upload_exists",
      message:
        "This environment already has a file named policy.md, which Dana Brooks reads; rename the file to upload it",
      readers: ["Dana Brooks"],
      statusCode: 409,
    });
    await openEdit();
    fireEvent.change(document.querySelector('input[type="file"]'), {
      target: { files: [new File(["# New"], "policy.md")] },
    });
    expect(
      await screen.findByText(/policy.md, which Dana Brooks reads/),
    ).toBeInTheDocument();
    expect(screen.queryByText("knowledge/policy.md")).toBeNull();
  });

  it("says so and won't save when the actor was removed elsewhere", async () => {
    await openEdit();
    save.mockRejectedValueOnce(DRAFT_CHANGED);
    axios.get.mockResolvedValue({ data: cast([], { revision: 4 }) });
    fireEvent.click(saveButton());
    await screen.findByText(/removed elsewhere/);
    expect(screen.getByLabelText(starred("Role (optional)"))).toHaveValue(
      "regional manager",
    );
    const saves = save.mock.calls.length;
    fireEvent.click(saveButton());
    expect(save.mock.calls.length).toBe(saves);
  });
});

describe("WorldActorsPanel", () => {
  beforeEach(() => {
    access.canEdit = true;
    mutate.mockReset();
    resetEdit.mockReset();
    refetch.mockReset();
    editState = { isPending: false, error: null };
    actorsData = cast([MANAGER]);
    actorsState = { isPending: false, isError: false };
    viewState = null;
    envDetail = undefined;
    detailAsked = undefined;
    answer = CLEAN;
    asked = undefined;
  });

  it("sends only a value edited in the fold after the fold is hidden again", async () => {
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    fireEvent.click(screen.getByRole("button", { name: MORE }));
    fireEvent.change(
      screen.getByLabelText("May agree to (optional, one per line)"),
      { target: { value: "A refund under $50" } },
    );
    // One toggle, as the design has it: the same label, open or closed.
    const toggle = screen.getByRole("button", { name: MORE });
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await settle();
    fireEvent.click(saveButton());
    expect(sent().op).toBe("replace");
    expect(sent().changes).toEqual({ may_agree: ["A refund under $50"] });
  });

  it("keeps Enter in a field from saving or closing the form", () => {
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    const name = screen.getByLabelText(starred("Name"));
    fireEvent.change(name, { target: { value: "Priya" } });
    fireEvent.submit(name.closest("form"));
    expect(mutate).not.toHaveBeenCalled();
    expect(screen.getByText("Save to draft")).toBeInTheDocument();
  });

  it("lists every attached file with its role, evaluator-only ones too, and changes a role at the cast's revision", () => {
    roleMutate.mockReset();
    actorsData = cast([MANAGER], {
      revision: 5,
      knowledge_sources: {
        files: ["knowledge/refunds.md"],
        records: [],
        roles: {
          "knowledge/refunds.md": "policy",
          "knowledge/answer-key.md": "evaluator_only",
        },
      },
    });
    render(<WorldActorsPanel envId="env-1" />);
    const card = within(screen.getByTestId("file-roles"));
    expect(card.getByLabelText(starred("answer-key.md"))).toHaveTextContent(
      "Evaluator only",
    );
    fireEvent.mouseDown(card.getByLabelText(starred("refunds.md")));
    fireEvent.click(screen.getByRole("option", { name: "Seed records" }));
    expect(roleMutate).toHaveBeenCalledWith({
      path: "knowledge/refunds.md",
      role: "seed_records",
      revision: 5,
    });
  });

  it("shows a viewer each file's role without letting them change it", () => {
    access.canEdit = false;
    actorsData = cast([MANAGER], {
      knowledge_sources: {
        files: ["knowledge/refunds.md"],
        records: [],
        roles: { "knowledge/refunds.md": "policy" },
      },
    });
    render(<WorldActorsPanel envId="env-1" />);
    const card = within(screen.getByTestId("file-roles"));
    expect(card.getByLabelText(starred("refunds.md"))).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(
      card.getByText("You don't have permission to edit this environment."),
    ).toBeInTheDocument();
  });

  it("keeps each file's role fixed while a build holds the panel", () => {
    actorsData = cast([MANAGER], {
      knowledge_sources: {
        files: ["knowledge/refunds.md"],
        records: [],
        roles: { "knowledge/refunds.md": "policy" },
      },
    });
    render(<WorldActorsPanel envId="env-1" lockReason="A build is running." />);
    const card = within(screen.getByTestId("file-roles"));
    expect(card.getByLabelText(starred("refunds.md"))).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("shows a skeleton while loading, with no count and nothing to add yet", () => {
    actorsData = undefined;
    actorsState = { isPending: true, isError: false };
    render(<WorldActorsPanel envId="env-1" />);
    expect(screen.getByRole("status")).toHaveTextContent("Loading the actors…");
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.getByText("Actors")).toBeInTheDocument();
    expect(screen.queryByText("Add actor")).toBeNull();
  });

  it("shows the skeleton, never a crash, when its first read is paused offline", () => {
    // React Query's paused first fetch: pending, not loading, and no data yet.
    actorsData = undefined;
    actorsState = {
      isPending: true,
      isLoading: false,
      isError: false,
      fetchStatus: "paused",
    };
    render(<WorldActorsPanel envId="env-1" />);
    expect(screen.getByRole("status")).toHaveTextContent("Loading the actors…");
    expect(screen.queryByText("Add actor")).toBeNull();
  });

  it("says the actors could not be loaded, offers a retry and nothing to add", () => {
    actorsData = undefined;
    actorsState = { isPending: false, isError: true };
    render(<WorldActorsPanel envId="env-1" />);
    expect(screen.getByText("Couldn't load the actors")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalled();
    expect(screen.queryByText("Add actor")).toBeNull();
  });

  it("keeps a cast already read when a refresh fails", () => {
    actorsState = { isPending: false, isError: true };
    render(<WorldActorsPanel envId="env-1" />);
    expect(screen.getByText("Actors (1)")).toBeInTheDocument();
    expect(screen.getByText("Add actor")).toBeInTheDocument();
  });

  it("says who the actors are above the cast", () => {
    render(<WorldActorsPanel envId="env-1" />);
    expect(
      screen.getByText(
        "Everyone simulated in this world, the customer included. Your agent's own workers aren't actors.",
      ),
    ).toBeInTheDocument();
  });

  it("gives the caller the scenario's task with how many personas it plays, from the environment", () => {
    envDetail = { overview: { personas_count: 3, scenario_count: 1 } };
    actorsData = cast([
      typedActor({
        id: "caller",
        name: "Dana",
        side: "caller",
        goal: "Get a refund",
        scenarios: 4,
      }),
      typedActor({
        id: "colleague",
        name: "Jordan Taylor",
        side: "caller",
        goal: "Help Dana",
        scenarios: 1,
      }),
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    expect(detailAsked).toBe("env-1");
    expect(
      screen.getByText("Has the scenario's task · plays 3 personas"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Get a refund/)).toBeNull();
    expect(screen.getByText("Pushes for: Help Dana")).toBeInTheDocument();
  });

  it.each([
    ["has not come back", undefined],
    ["has no persona count", { overview: { scenario_count: 2 } }],
  ])(
    "gives the caller the scenario's task and counts its scenarios once when the environment %s",
    (_, detail) => {
      envDetail = detail;
      actorsData = cast([
        typedActor({
          id: "caller",
          name: "Dana",
          side: "caller",
          scenarios: 2,
        }),
      ]);
      render(<WorldActorsPanel envId="env-1" />);
      expect(screen.getByText("Has the scenario's task")).toBeInTheDocument();
      expect(screen.getAllByText(/2 scenarios/i)).toHaveLength(1);
    },
  );

  it("lists the whole cast in one list, in the cast's order, under In this environment", () => {
    actorsData = cast([
      typedActor({ id: "caller", name: "Dana", side: "caller" }),
      typedActor({
        id: "colleague",
        name: "Jordan Taylor",
        side: "caller",
        channel: "audio_mix",
      }),
      MANAGER,
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    expect(screen.getByText("Actors (3)")).toBeInTheDocument();
    expect(
      screen.getByText(ACTORS_COPY.worldActors.inThisEnvironment),
    ).toBeInTheDocument();
    expect(screen.queryByTestId(/^actors-side-/)).toBeNull();
    const names = screen
      .getAllByRole("button", { name: /^Edit / })
      .map((one) => one.getAttribute("aria-label"));
    expect(names).toEqual([
      "Edit Dana",
      "Edit Jordan Taylor",
      "Edit Priya Raman",
    ]);
  });

  it("adds an actor from the cast's new_actor with one Add actor button", () => {
    actorsData = cast([]);
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    expect(screen.queryByRole("menu")).toBeNull();
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Jordan" },
    });
    fireEvent.click(saveButton());
    expect(sent()).toMatchObject({
      op: "create",
      changes: { side: "world", name: "Jordan" },
    });
    expect(sent().changes).not.toHaveProperty("channel");
  });

  it("lists each actor with what it may do, when it comes in and its fallback, as the cast states them", () => {
    actorsData = cast([
      {
        ...MANAGER,
        when_label: "When the agent calls crm.request_approval",
        fallback: {
          kind: "actor",
          value: "lead_one",
          label: "Sam Rivera answers instead",
        },
        scenarios: 2,
      },
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    expect(screen.getByText("Acts in the world")).toBeInTheDocument();
    expect(
      screen.getByText("When the agent calls crm.request_approval"),
    ).toBeInTheDocument();
    expect(screen.getByText("In 2 scenarios")).toBeInTheDocument();
    expect(screen.queryByText(/^May do:/)).toBeNull();
    fireEvent.click(screen.getByText("What they see"));
    expect(screen.getByText("Their part")).toBeInTheDocument();
    expect(
      screen.getByText("May do: crm.approve_discount"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("If they do not answer: Sam Rivera answers instead"),
    ).toBeInTheDocument();
    expect(screen.getByText(/Unsaved changes/)).toBeInTheDocument();
  });

  it("marks a permitted action this world no longer has", () => {
    actorsData = cast([
      {
        ...MANAGER,
        permitted_actions: ["crm.approve_discount", "crm.old"],
        permissions: [
          { action: "crm.approve_discount", in_world: true },
          { action: "crm.old", in_world: false },
        ],
      },
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByText("What they see"));
    expect(
      screen.getByText(
        /May do: crm.approve_discount, crm.old \(not an action of this world\)/,
      ),
    ).toBeInTheDocument();
  });

  it("tags the caller with no way of taking part, and keeps a long comes-in tag to one line", () => {
    const long =
      "When the agent says refund, cancel, manager, supervisor, chargeback or complaint";
    actorsData = cast([
      typedActor({ id: "caller", name: "The caller", side: "caller" }),
      { ...MANAGER, when_label: long },
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    expect(screen.getAllByText("Acts in the world")).toHaveLength(1);
    const tag = screen
      .getAllByText(long)
      .find((one) => one.closest(".MuiChip-root"));
    // Tags keep the chip's own height; a cut-off one shows in full on hover.
    expect(tag).toHaveStyle({ whiteSpace: "nowrap", textOverflow: "ellipsis" });
  });

  it("shows how a speaking actor joins and how loud it is as tags", () => {
    actorsData = cast([
      typedActor({
        id: "colleague",
        name: "Jordan Taylor",
        side: "caller",
        channel: "audio_mix",
        scenarios: 2,
      }),
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    for (const tag of [
      "Heard nearby",
      "Loudness automatic",
      "From the start",
      "In 2 scenarios",
    ])
      expect(screen.getByText(tag)).toBeInTheDocument();
    expect(screen.queryByText("Acts in the world")).toBeNull();
  });

  it("shows who can reach whom as a table, one row per actor, once there is more than one actor", () => {
    render(<WorldActorsPanel envId="env-1" />);
    expect(screen.queryByText("Who can reach whom")).toBeNull();
    actorsData = cast([
      { ...MANAGER, reaches: ["caller"], when_label: "When contacted" },
      // Who reaches or brings in whom reads by person, since a role can be shared.
      typedActor({
        id: "caller",
        name: "Dana",
        role: "Customer",
        side: "caller",
        parent: "manager",
      }),
    ]);
    const { container } = render(<WorldActorsPanel envId="env-2" />);
    expect(
      within(container).getByText("Who can reach whom"),
    ).toBeInTheDocument();
    const table = within(container).getByRole("table");
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((one) => one.textContent),
    ).toEqual(["Actor", "Comes in", "Brought in by", "Its actions reach"]);
    const [priya, dana] = within(table)
      .getAllByRole("row")
      .slice(1)
      .map((row) =>
        within(row)
          .getAllByRole("cell")
          .map((one) => one.textContent),
      );
    expect(priya).toEqual([
      "sales manager · Priya Raman",
      "When contacted",
      "—",
      "Dana",
    ]);
    expect(dana[0]).toBe("Customer · Dana");
    expect(dana[2]).toBe("Priya Raman");
    expect(dana[3]).toBe("No other actor");
    expect(
      within(container).getByRole("button", { name: "Limits" }),
    ).toBeInTheDocument();
    expect(within(container).queryByText("Save limits to draft")).toBeNull();
  });

  it("keeps limits typed but not saved when another change moves the cast", () => {
    const { rerender } = render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: "Limits" }));
    fireEvent.change(
      screen.getByLabelText(starred("How many at once on a call")),
      {
        target: { value: "3" },
      },
    );
    actorsData = cast([MANAGER, typedActor({ id: "ops", name: "Ops" })], {
      revision: 4,
    });
    rerender(<WorldActorsPanel envId="env-1" />);
    expect(
      screen.getByLabelText(starred("How many at once on a call")),
    ).toHaveValue("3");
  });

  it("says there is no caller only when the cast says so and has actors", () => {
    const notice = ACTORS_COPY.noCaller;
    render(<WorldActorsPanel envId="env-1" />);
    expect(screen.getByText(notice)).toBeInTheDocument();
    actorsData = cast([]);
    const empty = render(<WorldActorsPanel envId="env-2" />);
    expect(within(empty.container).queryByText(notice)).toBeNull();
    actorsData = cast([MANAGER], { has_caller: true });
    const withCaller = render(<WorldActorsPanel envId="env-3" />);
    expect(within(withCaller.container).queryByText(notice)).toBeNull();
  });

  it("shows what an actor sees and never sees in plain words", () => {
    render(<WorldActorsPanel envId="env-1" locked />);
    fireEvent.click(screen.getByText("What they see"));
    expect(
      screen.getByText("What they push for: Approve fast"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("What they know: The limit is 25%"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("How they behave: Answers after 5 s"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Grader material: solution, sub goals"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "What the 3 other actors each keep to themselves: goal, prompt",
      ),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByText("Hide what they see"));
    expect(screen.getByText("What they see")).toBeInTheDocument();
  });

  it("adds someone in the world with every field, sending only what was set, as typed changes", () => {
    actorsData = cast([], { source: "saved", revision: 0 });
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.change(screen.getByLabelText(starred("Id")), {
      target: { value: "manager" },
    });
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Priya" },
    });
    fireEvent.change(
      screen.getByLabelText(
        starred("They give up when (optional, one per line)"),
      ),
      { target: { value: "She has decided" } },
    );
    fireEvent.click(screen.getByRole("button", { name: MORE }));
    addFact("The limit is 25%");
    choose("Answers", "After a delay");
    // A delay with its seconds cleared, which the server would take as none; Save asks for them.
    fireEvent.change(screen.getByLabelText(starred("Seconds")), {
      target: { value: "" },
    });
    refusesSave();
    expect(
      screen.getByLabelText(starred("Seconds")),
    ).toHaveAccessibleDescription("Give the seconds, or 0 for no delay.");
    fireEvent.change(screen.getByLabelText(starred("Seconds")), {
      target: { value: "5" },
    });
    fireEvent.mouseDown(
      screen.getByLabelText(starred("World actions they may take (optional)")),
    );
    expect(screen.getByText("Approve a pending discount")).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("option", { name: /crm.approve_discount/ }),
    );
    comeIn("When the agent calls an action");
    choose("The action", "crm.request_approval");
    fireEvent.click(saveButton());
    expect(sent()).toEqual({
      op: "create",
      id: "manager",
      revision: 0,
      shareActions: [],
      changes: {
        side: "world",
        name: "Priya",
        stop_when: ["She has decided"],
        facts: ["The limit is 25%"],
        response_timing: { kind: "delayed", seconds: 5 },
        permitted_actions: ["crm.approve_discount"],
        trigger: { kind: "on_tool", tool: "crm.request_approval" },
      },
    });
  });

  it("shows the conflict the server finds before saving, and saves the action shared only once confirmed", () => {
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Lena" },
    });
    expect(screen.queryByTestId("actor-permission-conflict")).toBeNull();
    answer = {
      ...CLEAN,
      conflicts: [
        {
          actor: "new",
          action: "crm.approve_discount",
          holder: "manager",
          holder_name: "Priya Raman",
        },
      ],
    };
    fireEvent.mouseDown(
      screen.getByLabelText(starred("World actions they may take (optional)")),
    );
    fireEvent.click(
      screen.getByRole("option", { name: /crm.approve_discount/ }),
    );
    const warning = screen.getByTestId("actor-permission-conflict");
    expect(warning).toHaveTextContent(
      "crm.approve_discount is held only by Priya Raman today",
    );
    refusesSave();
    fireEvent.click(
      within(warning).getByLabelText(starred("Both should have it")),
    );
    fireEvent.click(saveButton());
    expect(sent().changes.permitted_actions).toEqual(["crm.approve_discount"]);
    expect(sent().shareActions).toEqual(["crm.approve_discount"]);
  });

  it("needs the confirmation again when the server finds another conflict after ticking", () => {
    const heldBy = (...actions) => ({
      ...CLEAN,
      conflicts: actions.map((action) => ({
        actor: "new",
        action,
        holder: "x",
        holder_name: "Ops Lead",
      })),
    });
    answer = heldBy("crm.approve_discount");
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Lena" },
    });
    const field = screen.getByLabelText(
      "World actions they may take (optional)",
    );
    fireEvent.mouseDown(field);
    fireEvent.click(
      screen.getByRole("option", { name: /crm.approve_discount/ }),
    );
    fireEvent.click(
      within(screen.getByTestId("actor-permission-conflict")).getByLabelText(
        "Both should have it",
      ),
    );
    expect(saveButton()).not.toBeDisabled();
    answer = heldBy("crm.approve_discount", "crm.request_approval");
    // The list stays open after a pick, so the next one is picked from it.
    fireEvent.click(
      screen.getByRole("option", { name: /crm.request_approval/ }),
    );
    refusesSave();
    expect(
      within(screen.getByTestId("actor-permission-conflict")).getByLabelText(
        "Both should have it",
      ),
    ).not.toBeChecked();
  });

  it("shows no conflict when the server finds none", () => {
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Lena" },
    });
    fireEvent.mouseDown(
      screen.getByLabelText(starred("World actions they may take (optional)")),
    );
    fireEvent.click(
      screen.getByRole("option", { name: /crm.request_approval/ }),
    );
    expect(
      screen.queryByTestId("actor-permission-conflict"),
    ).not.toBeInTheDocument();
    fireEvent.click(saveButton());
    expect(sent().shareActions).toEqual([]);
  });

  it("keeps Save on while checking; a click during the check waits on the button, then saves", () => {
    answer = undefined;
    const { rerender } = render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Lena" },
    });
    expect(saveButton()).toBeEnabled();
    expect(screen.queryByText("Checking…")).toBeNull();
    fireEvent.click(saveButton());
    expect(mutate).not.toHaveBeenCalled();
    expect(within(saveButton()).getByRole("progressbar")).toBeInTheDocument();
    // Leaving waits too, so the waiting save can't land behind the discard dialog.
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(
      screen.queryByRole("dialog", { name: /Discard changes/ }),
    ).toBeNull();
    answer = CLEAN;
    rerender(<WorldActorsPanel envId="env-1" />);
    expect(sent()).toMatchObject({ op: "create", changes: { name: "Lena" } });
  });

  it("closes an existing actor's form on Save when nothing really changed, sending nothing", () => {
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    const name = screen.getByLabelText(starred("Name"));
    fireEvent.change(name, { target: { value: "Priya R." } });
    fireEvent.change(name, { target: { value: "Priya Raman " } });
    expect(saveButton()).toBeEnabled();
    fireEvent.click(saveButton());
    expect(mutate).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Save to draft" })).toBeNull();
  });

  it("shows a problem live on a field you changed and filled, and keeps empty required fields quiet until Save", () => {
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    answer = {
      ...CLEAN,
      problems: [{ field: "name", message: "Give them a name." }],
    };
    fireEvent.change(screen.getByLabelText(starred("Role (optional)")), {
      target: { value: "Sales manager" },
    });
    expect(screen.queryByText("Give them a name.")).toBeNull();
    answer = {
      ...CLEAN,
      problems: [
        { field: "name", message: "Another actor is called Ops Lead." },
      ],
    };
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Ops Lead" },
    });
    expect(
      screen.getByText("Another actor is called Ops Lead."),
    ).toBeInTheDocument();
    // Save stays open until its first click, which is the final check.
    expect(saveButton()).toBeEnabled();
    // Emptied again, a missing name waits for Save like any empty required field.
    answer = {
      ...CLEAN,
      problems: [{ field: "name", message: "Give them a name." }],
    };
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "" },
    });
    expect(screen.queryByText("Give them a name.")).toBeNull();
    expect(screen.queryByText("Checking…")).toBeNull();
    fireEvent.click(saveButton());
    expect(screen.getByText("Give them a name.")).toBeInTheDocument();
  });

  it("shows a server problem under its field and keeps Save off", async () => {
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Priya Nair" },
    });
    const token = screen.getByRole("button", {
      name: "Change Waits, in seconds (optional)",
    });
    const wait = screen.getByLabelText(starred("Waits, in seconds (optional)"));
    expect(token).toBeVisible();
    answer = {
      ...CLEAN,
      problems: [
        { field: "timeout_seconds", message: "A wait is 0 seconds or more" },
      ],
    };
    fireEvent.change(wait, { target: { value: "-5" } });
    // An edited, filled field shows its problem live, under the sentence that holds it.
    await settle();
    expect(token).toHaveAccessibleDescription("A wait is 0 seconds or more");
    expect(screen.getByText("A wait is 0 seconds or more")).toBeVisible();
    expect(screen.queryByTestId("actor-problems")).toBeNull();
    fireEvent.click(saveButton());
    refusesSave();
    answer = CLEAN;
    fireEvent.change(wait, { target: { value: "2.5" } });
    await settle();
    expect(screen.queryByText("A wait is 0 seconds or more")).toBeNull();
    expect(saveButton()).toBeEnabled();
    fireEvent.click(saveButton());
    expect(sent().changes.timeout_seconds).toBe(2.5);
  });
  it("shows the server's id problem under Id, and the id rule in its words", () => {
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    expect(
      screen.getByText(/1 to 64 lowercase letters, digits or underscores\./),
    ).toBeInTheDocument();
    answer = {
      ...CLEAN,
      problems: [{ field: "id", message: "caller is kept by the environment" }],
    };
    fireEvent.change(screen.getByLabelText(starred("Id")), {
      target: { value: "caller" },
    });
    fireEvent.click(saveButton());
    expect(
      screen.getByText("caller is kept by the environment"),
    ).toBeInTheDocument();
    refusesSave();
  });

  it("shows the id the server would give until one is typed, and sends none of its own", () => {
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    expect(screen.getByLabelText(starred("Id"))).toHaveValue("");
    answer = { ...CLEAN, suggested_id: "sam_lee_2" };
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Sam Lee" },
    });
    expect(screen.getByLabelText(starred("Id"))).toHaveValue("sam_lee_2");
    fireEvent.click(saveButton());
    expect(sent()).not.toHaveProperty("id");
  });

  it("sends no id when a typed id is cleared", () => {
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.change(screen.getByLabelText(starred("Id")), {
      target: { value: "x" },
    });
    fireEvent.change(screen.getByLabelText(starred("Id")), {
      target: { value: "" },
    });
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Ravi Kumar" },
    });
    fireEvent.click(saveButton());
    expect(sent()).not.toHaveProperty("id");
  });

  it("will not save an actor the server says is too long, and says by how much", () => {
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Priya Nair" },
    });
    answer = { ...CLEAN, over_by: 4200 };
    addFact("a long fact");
    fireEvent.click(saveButton());
    expect(
      screen.getByText(/4,200 characters too long to save/),
    ).toBeInTheDocument();
    refusesSave();
  });

  it("keeps their part in a run and what they know on screen, and folds what most actors leave empty", () => {
    actorsData = cast([]);
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    const always = [
      "Change How they behave (optional)",
      "Comes in",
      "World actions they may take (optional)",
      "How they act in the world",
      "Answers",
      "Change Waits, in seconds (optional)",
      "If they do not answer",
      "Change They give up when (optional, one per line)",
      "Change Hands over when (optional, one per line)",
      "Fact",
      "Files and records",
    ];
    const folded = [
      "Change What they push for (optional)",
      "Change May agree to (optional, one per line)",
      "Change Keeps to themselves (optional, one per line)",
    ];
    for (const name of always)
      expect(screen.getByRole("button", { name })).toBeVisible();
    // Folded, they are out of the way of the keyboard and assistive tech.
    for (const name of folded)
      expect(screen.queryByRole("button", { name })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: MORE }));
    for (const name of folded)
      expect(screen.getByRole("button", { name })).toBeVisible();
    // "Brought in by" sits in the fold, so its note does too.
    expect(
      screen.getByText(/Given to them as background whenever they speak/),
    ).toBeVisible();
    expect(screen.queryByText(/not used by runs/)).toBeNull();
  });
  it("labels the role required when the chosen channel requires it", () => {
    actorsData = cast([]);
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    expect(
      screen.getByLabelText(starred("Role (optional)")),
    ).toBeInTheDocument();
    takePart("Heard nearby");
    expect(screen.getByLabelText(starred("Role"))).toBeInTheDocument();
    expect(screen.getByText("a voice near the person")).toBeInTheDocument();
  });

  it("adds an actor who speaks with a channel and its loudness, and every other field too", () => {
    actorsData = cast([]);
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    expect(
      screen.getByRole("button", {
        name: starred("World actions they may take (optional)"),
      }),
    ).toBeInTheDocument();
    takePart("Heard nearby");
    fireEvent.change(screen.getByLabelText(starred("Id")), {
      target: { value: "colleague" },
    });
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Jordan" },
    });
    const loudness = screen.getByRole("button", {
      name: "How loud, next to the user (optional)",
    });
    expect(loudness).toHaveTextContent("automatic loudness");
    fireEvent.mouseDown(loudness);
    expect(
      screen.getByText(
        "Automatic: each call picks between 33% and 67% of the user's voice",
      ),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("option", { name: "50% of the user's voice" }),
    );
    expect(loudness).toHaveTextContent("50% of the user's voice");
    choose("Gender", "Female");
    choose("Age", "60+");
    fireEvent.click(saveButton());
    expect(sent().id).toBe("colleague");
    expect(sent().changes).toEqual({
      side: "caller",
      name: "Jordan",
      channel: "audio_mix",
      loudness_ratio: 0.5,
      gender: "female",
      age_group: "60+",
    });
  });
  it("offers loudness only on a channel the cast says has one", () => {
    actorsData = cast([]);
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    takePart("Takes the phone");
    expect(
      screen.queryByRole("button", {
        name: "How loud, next to the user (optional)",
      }),
    ).toBeNull();
  });

  it("changes only how an actor sounds", () => {
    actorsData = cast([
      typedActor({
        id: "colleague",
        name: "Jordan Taylor",
        side: "caller",
        channel: "audio_handoff",
        persona: { gender: "male", age_group: "32-40", occupation: "Engineer" },
      }),
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    // A stored age the server no longer offers still reads as stored.
    expect(screen.getByRole("button", { name: "Age" })).toHaveTextContent(
      "32-40",
    );
    choose("Accent", "Indian");
    fireEvent.click(saveButton());
    expect(sent()).toMatchObject({
      op: "replace",
      actorId: "colleague",
      changes: { accent: "Indian" },
    });
  });

  it("says a change made offline is kept and saves once back online", () => {
    editState = { isPending: true, isPaused: true, error: null };
    render(<WorldActorsPanel envId="env-1" />);
    expect(
      screen.getByText(
        "No connection: your change is kept and saves once you are back online",
      ),
    ).toBeInTheDocument();
  });

  it("offers any actor, one who speaks too, to be brought in by, and sends who was picked", () => {
    actorsData = cast([
      typedActor({
        id: "colleague",
        name: "Jordan Taylor",
        channel: "audio_mix",
      }),
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.click(screen.getByRole("button", { name: MORE }));
    choose("Brought in by (optional)", "Jordan Taylor");
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Sam" },
    });
    fireEvent.click(saveButton());
    expect(sent().changes).toMatchObject({ parent: "colleague", name: "Sam" });
  });

  it("opens a fresh form for the next actor after a save", () => {
    mutate.mockImplementation((_change, options) => options?.onSuccess?.());
    actorsData = cast([]);
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Priya Raman" },
    });
    fireEvent.change(screen.getByLabelText(starred("Role (optional)")), {
      target: { value: "store manager" },
    });
    fireEvent.click(saveButton());
    addActor();
    expect(screen.getByLabelText(starred("Role (optional)"))).toHaveValue("");
  });

  it("sends only the name when only the name is edited", () => {
    actorsData = cast([
      {
        ...MANAGER,
        activation: {
          ...MANAGER.activation,
          trigger: { kind: "after_seconds", seconds: 30 },
        },
      },
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Priya R." },
    });
    fireEvent.click(saveButton());
    expect(sent()).toEqual({
      op: "replace",
      actorId: "manager",
      revision: 3,
      shareActions: [],
      changes: { name: "Priya R." },
    });
  });

  it("names how an actor comes in as the server says, and going back to it in Comes in is no change", async () => {
    actorsData = cast([
      {
        ...MANAGER,
        activation: {
          ...MANAGER.activation,
          trigger: { kind: "after_seconds", seconds: 30 },
        },
        when_label: "30 s after the start",
      },
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    expect(screen.getByText("30 s after the start")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    expect(screen.getByRole("button", { name: "Comes in" })).toHaveTextContent(
      "At a set time",
    );
    expect(
      screen.getByLabelText(starred("Seconds after the start")),
    ).toHaveValue(30);
    comeIn("When the agent contacts them");
    expect(saveButton()).not.toBeDisabled();
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    comeIn("At a set time");
    refusesSave();
  });

  it("keeps a trigger the form cannot make by the server's words, until another is picked", () => {
    actorsData = cast([
      {
        ...MANAGER,
        activation: {
          ...MANAGER.activation,
          trigger: { kind: "probability", p: 0.25 },
        },
        editable_trigger: false,
        when_label: "In about 25% of calls",
      },
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    expect(screen.getByLabelText(starred("Comes in"))).toHaveTextContent(
      "In about 25% of calls",
    );
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Priya R." },
    });
    fireEvent.click(saveButton());
    expect(sent().changes).toEqual({ name: "Priya R." });
  });

  it("shows the server's problem with how an actor comes in under the trigger input left empty", async () => {
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    answer = {
      ...CLEAN,
      problems: [
        { field: "trigger", message: "Pick the action that brings them in" },
      ],
    };
    comeIn("When the agent calls an action");
    fireEvent.click(saveButton());
    refusesSave();
    // The trigger's own empty input carries the problem, not Comes in.
    expect(
      screen.getByLabelText(starred("The action")),
    ).toHaveAccessibleDescription("Pick the action that brings them in");
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    expect(
      screen.getByLabelText(starred("Comes in")),
    ).not.toHaveAccessibleDescription("Pick the action that brings them in");
    answer = CLEAN;
    choose("The action", "crm.approve_discount");
    expect(saveButton()).not.toBeDisabled();
  });

  it("keeps a field that appears after Save quiet until the next Save", async () => {
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    answer = {
      ...CLEAN,
      problems: [
        { field: "trigger", message: "Pick the action that brings them in" },
      ],
    };
    comeIn("When the agent calls an action");
    fireEvent.click(saveButton());
    expect(
      screen.getByText("Pick the action that brings them in"),
    ).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    answer = {
      ...CLEAN,
      problems: [
        { field: "trigger", message: "Give the seconds after the start" },
      ],
    };
    comeIn("At a set time");
    expect(
      screen.getByLabelText(starred("Seconds after the start")),
    ).not.toHaveAttribute("aria-invalid", "true");
    expect(screen.queryByText("Give the seconds after the start")).toBeNull();
    fireEvent.click(saveButton());
    expect(
      screen.getByLabelText(starred("Seconds after the start")),
    ).toHaveAccessibleDescription("Give the seconds after the start");
  });

  it("keeps the form open and Save off while the record match is half-typed JSON, and asks the server nothing", () => {
    actorsData = cast([MANAGER], { knowledge_sources: WITH_RECORDS });
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Priya Nair" },
    });
    comeIn("Once a record exists");
    fireEvent.change(screen.getByLabelText(starred("Matching (optional)")), {
      target: { value: '{"status": ' },
    });
    expect(asked).toBeNull();
    expect(
      screen.getByLabelText(starred("Matching (optional)")),
    ).toBeInTheDocument();
    refusesSave();
  });

  it("sends a cap as typed, the server saying when it is not a whole number", () => {
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    const cap = screen.getByLabelText(
      starred("Most turns in a call (optional)"),
    );
    answer = {
      ...CLEAN,
      problems: [
        { field: "max_turns", message: "A whole number above 0, or empty" },
      ],
    };
    fireEvent.change(cap, { target: { value: "2.7" } });
    fireEvent.click(saveButton());
    refusesSave();
    expect(
      screen.getByText("A whole number above 0, or empty"),
    ).toBeInTheDocument();
    answer = CLEAN;
    fireEvent.change(cap, { target: { value: "3" } });
    fireEvent.click(saveButton());
    expect(sent().changes.max_turns).toBe(3);
  });

  it("lists a server problem on a field not on screen above Save, so Save is never off without a reason", () => {
    // A world actor shows no lines-cap field, so that problem goes above Save.
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    answer = {
      ...CLEAN,
      problems: [{ field: "max_lines", message: "max_lines must be above 0" }],
    };
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Priya R." },
    });
    fireEvent.click(saveButton());
    expect(screen.getByTestId("actor-problems")).toHaveTextContent(
      "max_lines must be above 0",
    );
    refusesSave();
  });

  it("never crashes on a record match of only spaces, and sends it as no match", () => {
    actorsData = cast([MANAGER], { knowledge_sources: WITH_RECORDS });
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.change(screen.getByLabelText(starred("Name")), {
      target: { value: "Priya Nair" },
    });
    comeIn("Once a record exists");
    fireEvent.change(screen.getByLabelText(starred("Matching (optional)")), {
      target: { value: "   " },
    });
    expect(
      screen.getByLabelText(starred("Matching (optional)")),
    ).toBeInTheDocument();
    expect(asked.changes.trigger.where).toEqual({});
  });

  it("shows a stored value even when its select doesn't list it, and the fallback in the server's words", () => {
    actorsData = cast([
      {
        ...MANAGER,
        kind: "robot",
        parent: "colleague",
        fallback: {
          kind: "actor",
          value: "colleague",
          label: "Jordan answers instead",
        },
      },
      typedActor({ id: "colleague", name: "Jordan", channel: "audio_mix" }),
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: "Edit Priya Raman" }));
    expect(screen.getByLabelText(starred("Kind (optional)"))).toHaveTextContent(
      "robot",
    );
    expect(
      screen.getByLabelText(starred("If they do not answer")),
    ).toHaveTextContent("Jordan answers instead");
    expect(
      screen.getByLabelText(starred("Brought in by (optional)")),
    ).toHaveTextContent("Jordan");
    expect(screen.getByLabelText(starred("Comes in"))).toHaveTextContent(
      "Present from the start",
    );
  });

  it("offers a fallback action's arguments only when the fallback picked is one of the actor's actions", () => {
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    expect(screen.queryByLabelText(starred("Taken with (JSON)"))).toBeNull();
    choose("If they do not answer", "crm.approve_discount is taken for them");
    fireEvent.change(screen.getByLabelText(starred("Taken with (JSON)")), {
      target: { value: '{"set": {"status": "declined"}}' },
    });
    fireEvent.click(saveButton());
    expect(sent().changes).toEqual({
      fallback: "crm.approve_discount",
      fallback_arguments: { set: { status: "declined" } },
    });
  });

  it("shows the fallback arguments' problem under If they go quiet while they are not valid JSON", () => {
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    choose("If they do not answer", "crm.approve_discount is taken for them");
    const taken = screen.getByLabelText(starred("Taken with (JSON)"));
    fireEvent.change(taken, { target: { value: "{not json" } });
    expect(
      screen.getByText("Write a JSON object, or leave it empty"),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: MORE })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    refusesSave();
  });
  it("shows a loading and a failed view inside the row, with a retry", () => {
    viewState = { isLoading: true };
    const { rerender } = render(<WorldActorsPanel envId="env-1" locked />);
    fireEvent.click(screen.getByText("What they see"));
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    const retry = vi.fn();
    viewState = { isError: true, refetch: retry };
    rerender(<WorldActorsPanel envId="env-1" locked />);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalled();
  });

  it.each([
    ["a gateway page with no sentence", { statusCode: 502 }, /Couldn't save/],
    ["a network failure", { message: "Network Error" }, /Couldn't save/],
    [
      "a refusal the server worded",
      { statusCode: 400, error: "actor_invalid", message: "Role is too long" },
      /Role is too long/,
    ],
  ])(
    "says what went wrong in the form and on the row: %s",
    (_, error, words) => {
      editState = { isPending: false, error };
      const { rerender } = render(<WorldActorsPanel envId="env-1" />);
      expect(screen.getByText(words)).toBeInTheDocument();
      editState = { isPending: false, error: null };
      rerender(<WorldActorsPanel envId="env-1" />);
      fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
      editState = { isPending: false, error };
      rerender(<WorldActorsPanel envId="env-1" />);
      expect(screen.getByText(words)).toBeInTheDocument();
    },
  );

  it("will not remove an actor the cast says cannot go, names its scenarios on hover, and offers no delete", async () => {
    actorsData = cast([
      {
        ...MANAGER,
        id: "temp",
        name: "Temp Tina",
        scenarios: 2,
        scenario_names: ["book-ride", "cancel-ride"],
        removable: false,
        removal_blocked_by: [
          "The backend's own in-use sentence.",
          "Fallback Fred has Temp Tina answer instead.",
        ],
      },
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: "Remove Temp Tina" }));
    expect(mutate).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
    const alert = screen.getByText("2 scenarios").closest("[role=alert]");
    expect(alert).toHaveTextContent(
      "Temp Tina is in 2 scenarios. Take Temp Tina out of those scenarios first. Fallback Fred has Temp Tina answer instead.",
    );
    expect(alert).not.toHaveTextContent("in-use sentence");
    fireEvent.mouseOver(within(alert).getByText("2 scenarios"));
    expect(await screen.findByText("cancel-ride")).toBeInTheDocument();
  });

  it("keeps how an actor joins fixed when the cast locks it, and says why in its words", () => {
    actorsData = cast([
      {
        ...MANAGER,
        channel: "audio_mix",
        scenarios: 2,
        scenario_names: ["book-ride", "cancel-ride"],
        locked_fields: [{ field: "channel", reason: "In 2 scenarios." }],
      },
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    expect(
      screen.getByText(/before changing how they join\.$/),
    ).toHaveTextContent(
      "Priya Raman is in 2 scenarios. Take Priya Raman out of those scenarios before changing how they join.",
    );
    for (const way of screen.getAllByRole("radio")) expect(way).toBeDisabled();
    expect(screen.getByRole("radio", { name: "Heard nearby" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
  });

  it("clears the in-use warning when a form opens", () => {
    actorsData = cast([
      { ...MANAGER, removable: false, removal_blocked_by: ["In 2 scenarios."] },
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Remove / }));
    expect(screen.getByText("In 2 scenarios.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    expect(screen.queryByText("In 2 scenarios.")).toBeNull();
  });

  it("removes an actor from the draft once confirmed, and a locked environment offers no edits", () => {
    const { unmount } = render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Remove / }));
    expect(mutate).not.toHaveBeenCalled();
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Remove",
      }),
    );
    expect(sent()).toEqual({
      op: "delete",
      actorId: "manager",
      revision: 3,
    });
    unmount();
    render(<WorldActorsPanel envId="env-1" locked />);
    expect(screen.queryByText("Add actor")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Remove / })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Edit / })).toBeNull();
    expect(
      screen.getByRole("button", { name: "What they see" }),
    ).toBeInTheDocument();
  });

  it("offers no other edit while a remove is in flight, so its answer can't be lost", () => {
    editState = {
      isPending: true,
      error: null,
      variables: { op: "delete", actorId: "manager" },
    };
    render(<WorldActorsPanel envId="env-1" />);
    expect(screen.getByRole("button", { name: /^Edit / })).toBeDisabled();
    expect(screen.getByRole("button", { name: /^Remove / })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Add actor" })).toBeDisabled();
  });

  it("still asks when an existing value was emptied and then folded away", async () => {
    const LABEL = "May agree to (optional, one per line)";
    actorsData = cast([
      {
        ...MANAGER,
        constraints: { ...MANAGER.constraints, may_agree: ["Up to 20%"] },
      },
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit / }));
    const fold = screen.getByRole("button", { name: MORE });
    fireEvent.click(fold);
    fireEvent.change(screen.getByLabelText(LABEL), {
      target: { value: "" },
    });
    fireEvent.click(fold);
    expect(fold).toHaveAttribute("aria-expanded", "false");
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(
      screen.getByRole("dialog", { name: /Discard changes/ }),
    ).toBeInTheDocument();
  });
  it("shows the role as the main label and the name as who they speak as", () => {
    actorsData = cast([
      MANAGER,
      typedActor({ id: "caller", name: "Dana", role: "", side: "caller" }),
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    const title = (text) =>
      screen.getByText(
        (_, el) => el?.tagName === "P" && el.textContent === text,
      );
    expect(title("sales manager · speaks as Priya Raman")).toBeInTheDocument();
    expect(title("Dana")).toBeInTheDocument();
  });

  it("lists several people in one role under that role, each by name", () => {
    actorsData = cast([
      MANAGER,
      typedActor({ id: "sam", name: "Sam Rivera", role: "Sales  Manager" }),
      typedActor({ id: "lee", name: "Lee", role: "Fraud desk" }),
    ]);
    render(<WorldActorsPanel envId="env-1" />);
    const text = (value) =>
      screen.getByText(
        (_, el) => el?.tagName === "P" && el.textContent === value,
      );
    expect(text("sales manager · 2 people")).toBeInTheDocument();
    expect(text("Priya Raman")).toBeInTheDocument();
    expect(text("Sam Rivera")).toBeInTheDocument();
    // A role with one person keeps its own row, above the groups, so no group is followed by a row outside it.
    const lone = text("Fraud desk · speaks as Lee");
    expect(
      lone.compareDocumentPosition(text("sales manager · 2 people")) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("offers the full name in a tooltip only when it is cut off", async () => {
    render(<WorldActorsPanel envId="env-1" locked />);
    const name = screen.getByText("sales manager");
    fireEvent.mouseEnter(name);
    await new Promise((resolve) => setTimeout(resolve, 500));
    expect(screen.queryByRole("tooltip")).toBeNull();
    fireEvent.mouseLeave(name);
    Object.defineProperty(name, "scrollWidth", { value: 200 });
    Object.defineProperty(name, "clientWidth", { value: 100 });
    fireEvent.mouseEnter(name);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Priya Raman");
  });

  it("asks before closing a form with typed values, and keeps them if you stay", async () => {
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    const name = screen.getByRole("textbox", { name: "Name" });
    fireEvent.change(name, { target: { value: "Sam Lee" } });
    fireEvent.keyDown(name, { key: "Escape" });
    const dialog = screen.getByRole("dialog", { name: /Discard changes/ });
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(await screen.findByRole("textbox", { name: "Name" })).toHaveValue(
      "Sam Lee",
    );
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    fireEvent.click(
      within(screen.getByRole("dialog", { name: /Discard changes/ })).getByRole(
        "button",
        { name: "Discard" },
      ),
    );
    expect(screen.queryByText("Save to draft")).toBeNull();
  });

  it("closes straight away with nothing typed, and when Cancel is pressed", () => {
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByText("Save to draft")).toBeNull();
    addActor();
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), {
      target: { value: "Sam Lee" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(
      screen.queryByRole("dialog", { name: /Discard changes/ }),
    ).toBeNull();
    expect(screen.queryByText("Save to draft")).toBeNull();
  });

  it("clears a failed remove's error when a form opens, and it can be dismissed", () => {
    editState = {
      isPending: false,
      error: new Error("fraud_desk depends on them"),
    };
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(resetEdit).toHaveBeenCalledTimes(1);
    addActor();
    expect(resetEdit).toHaveBeenCalledTimes(2);
  });

  it("leaves an open view open when a remove is cancelled", async () => {
    render(<WorldActorsPanel envId="env-1" />);
    fireEvent.click(screen.getByText("What they see"));
    fireEvent.click(screen.getByRole("button", { name: /^Remove / }));
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Cancel",
      }),
    );
    expect(await screen.findByText("Hide what they see")).toBeInTheDocument();
  });

  it("will not close or discard the form while a save is in flight", () => {
    const { rerender } = render(<WorldActorsPanel envId="env-1" />);
    addActor();
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), {
      target: { value: "Sam Lee" },
    });
    editState = { isPending: true, error: null };
    rerender(<WorldActorsPanel envId="env-1" />);
    fireEvent.keyDown(screen.getByRole("textbox", { name: "Name" }), {
      key: "Escape",
    });
    expect(
      screen.queryByRole("dialog", { name: /Discard changes/ }),
    ).toBeNull();
    expect(screen.getByText("Save to draft")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
  });

  it("does not ask once typed text has been deleted again", () => {
    render(<WorldActorsPanel envId="env-1" />);
    addActor();
    const name = screen.getByRole("textbox", { name: "Name" });
    fireEvent.change(name, { target: { value: "Sam Lee" } });
    fireEvent.change(name, { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(
      screen.queryByRole("dialog", { name: /Discard changes/ }),
    ).toBeNull();
    expect(screen.queryByText("Save to draft")).toBeNull();
  });

  it("shows Not set for a value with nothing in it", () => {
    render(<WorldActorsPanel envId="env-1" locked />);
    fireEvent.click(screen.getByText("What they see"));
    expect(screen.getByText("Not set").parentElement).toHaveTextContent(
      "What they may agree to and keep to themselves: Not set",
    );
  });

  it("lists the policy points waiting for a decision above the cast, to accept as written or edit an actor for", () => {
    acceptMutate.mockReset();
    actorsData = cast([MANAGER], {
      unresolved: [
        {
          policy: "Discounts over 25% need the VP",
          why: "no record holds the VP's approval",
          actor: "manager",
        },
      ],
    });
    render(<WorldActorsPanel envId="env-1" />);
    const block = screen.getByTestId("needs-decision");
    expect(within(block).getByText("Needs your decision")).toBeInTheDocument();
    expect(
      within(block).getByText("Discounts over 25% need the VP"),
    ).toBeInTheDocument();
    expect(within(block).getByText(/About Priya Raman/)).toBeInTheDocument();
    fireEvent.click(
      within(block).getByRole("button", { name: "Accept as written" }),
    );
    expect(acceptMutate).toHaveBeenCalledWith(
      { policy: "Discounts over 25% need the VP", revision: 3 },
      expect.any(Object),
    );
    fireEvent.click(within(block).getByRole("button", { name: "Edit actor" }));
    expect(screen.getByLabelText(starred("Role (optional)"))).toHaveValue(
      "sales manager",
    );
  });

  it("offers Add actor for a point no actor owns, opening the form straight away", () => {
    actorsData = cast([MANAGER], {
      unresolved: [
        {
          policy: "Refunds above $500 need finance",
          why: "no actor owns the finance decision",
          actor: null,
        },
      ],
    });
    render(<WorldActorsPanel envId="env-1" />);
    const block = screen.getByTestId("needs-decision");
    fireEvent.click(within(block).getByRole("button", { name: "Add actor" }));
    expect(screen.queryByRole("menu")).toBeNull();
    expect(
      screen.getByText(new RegExp(ACTORS_COPY.worldActors.form.newActor)),
    ).toBeInTheDocument();
  });

  it("shows no decision block when nothing is waiting", () => {
    render(<WorldActorsPanel envId="env-1" />);
    expect(screen.queryByTestId("needs-decision")).toBeNull();
  });
});

describe("WorldActorsPanel for a viewer", () => {
  beforeEach(() => {
    access.canEdit = false;
    realHooks = false;
    editState = { isPending: false };
    actorsState = { isPending: false, isError: false };
    actorsData = cast([MANAGER]);
    envDetail = undefined;
  });

  afterEach(() => {
    access.canEdit = true;
  });

  it("keeps Add, Edit and Remove off and says why", () => {
    render(<WorldActorsPanel envId="env-1" />);

    expect(screen.getByRole("button", { name: "Add actor" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: /Edit Priya Raman/ }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: /Remove Priya Raman/ }),
    ).toBeDisabled();
    expect(
      screen.getAllByLabelText("You don't have permission to change actors.")
        .length,
    ).toBeGreaterThan(0);
    expect(mutate).not.toHaveBeenCalled();
  });
});
