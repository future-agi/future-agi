import { ACTOR_CHANNEL_LABELS } from "src/components/VoiceDetailDrawerV2/constants";

// Every copy string on the Actors tab, so nothing is inlined in the JSX.
export const ACTORS_COPY = {
  scenarioActions: {
    takes: (action, when) => `Takes ${action} · ${when}`,
  },
  limits: {
    title: "Limits",
    subtitle:
      "Every limit on actors is a setting. Empty is the default for the channel; none is no limit.",
    labels: {
      max_active: "How many at once on a call",
      caller_takes_back_after_turns: "Caller takes back after agent turns",
      actor_seconds_per_call: "Seconds of actors per call",
      max_messages: "Most messages in a conversation before the run",
      live_turns_per_actor: "Most turns each actor takes during a run",
      live_turns_per_trial: "Most turns all actors take together in a run",
    },
    none: "none",
    model: "Model actors are played on",
    modelHelp: "Each actor can also have its own",
    callerModel: "The caller's model",
    save: "Save limits to draft",
    saveFailed: "The limits could not be saved",
    scenarioOverride: "A scenario can set its own values for any of these.",
  },
  relations: {
    title: "How they connect",
    subtitle: "Who can reach whom in a run",
    agent: "Agent",
    canReach: "can reach them through its actions",
  },
  showSettings: "Limits",
  hideSettings: "Hide limits",
  noCaller:
    "There is no caller record yet. The caller is an actor too: the builder writes one when it builds or first edits this environment, or add one with the id caller.",
  callActors: {
    title: (n) => (n ? `Actors (${n})` : "Actors"),
    subtitle:
      "People on the person's side who are not the person. Change them in the builder chat.",
    channels: ACTOR_CHANNEL_LABELS,
    scenarios: (n) => (n ? `In ${n} scenario${n === 1 ? "" : "s"}` : null),
  },

  spec: {
    theirPart: "Their part",
    whatTheySee: (name) => (name ? `What ${name} sees` : "What they see"),
    tests: "Tests",
    howTheyJoin: "How they join",
    whenTheyComeIn: "When they come in",
    actions: "Actions they may take",
    onlyTalk: "None, they only talk",
    voice: "Voice",
    canApprove: "Can approve",
    answersWithin: (seconds) =>
      seconds >= 60
        ? `answers within ${Math.round(seconds / 60)} min`
        : `answers within ${Math.round(seconds)} s`,
    ifNoAnswer: "If they don't answer",
    traits: "Traits",
    note: "Note",
    graderAlways: "The evaluator's expected answers, hidden checks and scoring",
    hiddenTask: "The scenario's hidden task, unless it is told",
    othersAlways: "What other actors keep to themselves",
    loadingLabels: ["Knows", "Can do", "Never sees"],
  },
  worldActors: {
    unresolved: {
      title: "Needs your decision",
      about:
        "Rules in the agent's material the builder could not give to an actor. Accept the cast as written, or edit an actor for the rule.",
      about_actor: (name) => `About ${name}`,
      accept: "Accept as written",
      edit: "Edit actor",
    },
    title: "Actors",
    groupTitle: (title, n) => (n ? `${title} (${n})` : title),
    intro:
      "Everyone simulated in this world, the customer included. Your agent's own workers aren't actors.",
    inEveryRun: "In every run",
    callerTask: (personas, scenarios) =>
      `Has the scenario's task · plays ${personas} persona${personas === 1 ? "" : "s"} across ${scenarios} scenario${scenarios === 1 ? "" : "s"}`,
    callerScenarios: (scenarios) =>
      `Has the scenario's task · in ${scenarios} scenario${scenarios === 1 ? "" : "s"}`,
    rowScenarios: (side, n) =>
      side === "world" ? `Used by ${n}` : `${n} scenario${n === 1 ? "" : "s"}`,
    notSet: "Not set",
    removeTitle: (name) => `Remove ${name}?`,
    removeBody: "They leave the draft. Saved versions keep them.",
    loading: "Loading the actors…",
    loadFailedTitle: "Couldn't load the actors",
    loadFailed: "Try again, or refresh the page.",
    viewFailedTitle: "Couldn't load what they see",
    saveFailed: "Couldn't save the change. Try again in a moment.",
    subtitle:
      "Everyone the agent deals with who is not the agent. Edits wait in the draft until you save.",
    unsaved: "Unsaved changes: saved with the environment's other changes",
    offline:
      "No connection: your change is kept and saves once you are back online",
    everyoneAbout:
      "Everyone the agent deals with who is not the agent: the caller, people with them, and people and systems in the world. Any actor can speak in the conversation, act through the world's actions, or both.",
    add: "Add actor",
    sides: {
      caller: {
        label: "On the caller's side",
        note: "Someone nearby, who takes the phone, or a second person in the chat",
      },
      world: {
        label: "In the world",
        note: "A manager who approves, a teammate on Slack, another company's system",
      },
    },
    emptySide: "No one here yet.",
    edit: "Edit",
    editNamed: (name) => `Edit ${name}`,
    remove: "Remove",
    removeNamed: (name) => `Remove ${name}`,
    empty: "No actors yet. Add one, or ask the builder chat.",
    notInWorld: "not an action of this world",
    neverSees: "Never sees",
    comesInDifferently: (n) =>
      `Comes in differently in ${n} scenario${n === 1 ? "" : "s"}`,
    loudnessShare: (ratio) =>
      `${Math.round(ratio * 100)}% as loud as the caller`,
    loudnessAutomatic: "Loudness automatic",
    graderMaterial: "Grader material",
    othersPrivate: (fields, count) =>
      `What the ${count === 1 ? "other actor keeps" : `${count} other actors each keep`} to themselves: ${fields}`,
    // An input missing here shows by its own name.
    inputs: {
      "actor.name": "Name",
      "actor.role": "Role",
      "actor.persona": "Persona",
      "actor.goal": "What they want",
      "actor.constraints": "What they may agree to and keep to themselves",
      "actor.behaviour": "How they behave",
      "actor.prompt": "Their prompt",
      "actor.surface": "How they reach the agent",
      "actor.knowledge": "What they know",
      "scenario.instruction": "What they do in this scenario",
      "scenario.knowledge": "What they know in this scenario",
      "caller.situation":
        "The caller's situation, without the caller's own details",
    },
    form: {
      createTitle: "Add actor",
      createSubtitle: (side) => `${side} · added to this environment's draft`,
      moreDetails: "More details",
      lessDetails: "Hide more details",
      moreDetailsHelp:
        'Given to them as background whenever they speak or decide in the moment. Someone who only takes the actions each scenario lists does not use them, and "Brought in by" is for reading only.',
      editTitle: (name) => `Edit ${name}`,
      id: "Id",
      idHelp: (rule) =>
        [
          "Made from the name; change it now if you like.",
          rule,
          "It never changes once saved.",
        ]
          .filter(Boolean)
          .join(" "),
      permittedUnknown: (ids) =>
        `${ids.join(", ")} ${ids.length === 1 ? "is not an action" : "are not actions"} of this world, so a run cannot use ${ids.length === 1 ? "it" : "them"}; remove ${ids.length === 1 ? "it" : "them"} or pick from the list`,
      idFixed:
        "Fixed once saved, so scenarios and past runs keep pointing at this actor.",
      name: "Name",
      nameHelp: "What others call them, such as Priya Raman",
      role: "Role (optional)",
      roleRequired: "Role",
      roleHelp:
        "Who they are, in a few words, such as a manager or a family member",
      tooLong: (over) =>
        `This actor is ${over.toLocaleString()} characters too long to save. Shorten what they know or their other long fields.`,
      kind: "Kind (optional)",
      parent: "Brought in by (optional)",
      parentHelp: "Someone already in the world who brings them in, if anyone",
      nobody: "No one",
      goal: "What they want (optional)",
      goalHelp:
        "Their own aim, which is not the agent's task, such as approve only refunds she can justify",
      mayAgree: "May agree to (optional, one per line)",
      private: "Keeps to themselves (optional, one per line)",
      escalateWhen: "Hands over when (optional, one per line)",
      stopWhen: "Is done when (optional, one per line)",
      facts: "What they know (optional, one per line)",
      factsHelp: "Facts they can use, such as the refund limit is $500",
      files: "Files they can read (optional)",
      filesHelp:
        "The environment's own documents. What only the grader reads and the files the test itself uses are never offered.",
      recordsRead: "Records they can read (optional)",
      recordsHelp:
        "Record collections in the world they can look up during a run",
      noFiles: "This environment has no documents an actor can read",
      upload: "Upload a document",
      uploading: "Uploading…",
      uploadHelp: (formats, size) =>
        `A policy, price list or note they know (${formats.join(", ")}, up to ${size}). Only actors you give it to can read it.`,
      uploadFailed: "The document could not be uploaded",
      noRecords: "This environment's world has no records yet",
      style: "How they behave (optional)",
      styleHelp: "Their manner, such as brisk and decides quickly",
      answers: "Answers",
      seconds: "Seconds",
      permitted: "World actions they may take (optional)",
      permittedHelp:
        "Pick from this environment's actions. The world refuses anything else they try and records the attempt.",
      noWorldActions:
        "This environment has no world actions: its tools run inside the agent, so no one in the world can act here.",
      permittedConflict: (action, holder) =>
        `${action} is held only by ${holder} today. Giving it here lets both take it.`,
      permittedShare: "Both should have it",
      trigger: "Comes in",
      triggerHelp:
        "When they first take part; a scenario can give them its own",
      triggerTool: "The action",
      triggerOnCall: "On its call number",
      triggerOnCallHelp: "Empty or 1 is the first call of the action",
      triggerChance: "Chance (%)",
      triggerChanceHelp:
        "How likely they come in on a call, above 0 and up to 100",
      triggerWords: "Words",
      triggerWordsHelp: "Separated by commas",
      triggerTurn: "From the agent's turn",
      triggerSeconds: "Seconds after the start",
      triggerCollection: "Records of",
      triggerWhere: "Matching (optional)",
      triggerWhereHelp:
        'Field values the record holds, such as {"status": "pending"}',
      takesAction: (action) => `${action} is taken for them`,
      fallbackArguments: "Taken with (JSON)",
      fallbackArgumentsHelp:
        'What the action records, e.g. {"where": {"status": "pending"}, "set": {"status": "declined"}}',
      fallbackArgumentsWrong: "Write a JSON object, or leave it empty",
      model: "Model they are played on",
      environmentModel: "The environment's model",
      modelHelp: "A cheaper model costs less per actor turn",
      caps: {
        max_turns: "Most turns in a call (optional)",
        max_lines: "Most lines in a call (optional)",
      },
      noLimitHelp: "Empty is no limit of their own",
      timeout: "Waits, in seconds (optional)",
      timeoutHelp:
        "How long the world waits for them; 0 waits as long as the call lasts",
      fallback: "If they do not answer",
      answeredBy: (name) => `${name} answers instead`,
      channel: "How they join the conversation",
      noChannel: "Doesn't speak in the conversation",
      problemsTitle: "Fix these before saving",
      checking: "Checking…",
      checkFailed: "Couldn't check this change. Try again in a moment.",
      retryCheck: "Try again",
      play: "How they act in the world",
      playHelp:
        "Deciding their own actions, they read what they see below and choose within what they may do; the world still refuses anything they may not.",
      noChannelHelp:
        "They act only through the world's actions. Pick how they join to have them speak too.",
      loudness: "How loud, next to the caller (optional)",
      loudnessAutomatic: (low, high) =>
        `Automatic: each call picks between ${low} and ${high} of the caller's voice`,
      loudnessFixed: (share) => `${share} of the caller's voice`,
      voice: "How they sound (optional)",
      voiceHelp:
        "Picks their voice on a call; left empty, a voice is chosen for them",
      gender: "Gender",
      ageGroup: "Age",
      accent: "Accent",
      anyVoice: "Any",
      changedElsewhere:
        "The actors were changed elsewhere while you were editing. This form now has the latest version with your edits kept. Check them and save again.",
      removedElsewhere:
        "This actor was removed elsewhere while you were editing, so these edits can't be saved.",
      cancel: "Cancel",
      discardTitle: "Discard changes?",
      discardBody:
        "What you typed here won't be saved. A document you uploaded is already in the draft and stays there; discard the draft to remove it.",
      discard: "Discard",
      save: "Save to draft",
      evaluatorOnly: "Evaluator only, never offered to an actor",
    },
  },

  fileRoles: {
    title: "Files",
    subtitle:
      "How the builder uses each attached file. Evaluator only files are kept from the agent and every actor.",
    roles: {
      policy: "Policy or reference",
      seed_records: "Seed records",
      evaluator_only: "Evaluator only",
    },
    noRole: "No role yet",
    seedContextOnly:
      "The agent's tools serve their own data here, so seed records are context only.",
    failed: "Couldn't change the role. Try again.",
  },
};
