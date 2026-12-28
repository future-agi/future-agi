export const BUILD_QUESTION_COPY = {
  badge: {
    waiting: "Action needed",
    parked: "Build paused",
  },
  types: {
    supply_missing_env_var: {
      title: (name: string) => `${name} is needed to run your agent`,
      body: (name: string, evidence?: string | null) =>
        evidence
          ? `Your code reads ${name} at ${evidence}, but it isn't set. Add it and the build continues from where it stopped.`
          : `Your code reads ${name}, but it isn't set. Add it and the build continues from where it stopped.`,
      secretHelper:
        "Stored encrypted. Never shown to the build agent or in logs.",
      primarySecret: "Add and continue",
      primaryNonSecret: "Continue",
      placeholderSecret: "Paste the secret value",
      placeholderNonSecret: "Enter value",
    },
    choose_entrypoint: {
      title: "Which file starts your agent?",
      body: "We found more than one way to start it.",
      primary: "Continue",
    },
    choose_build_override: {
      python_version: {
        title: "Pick a Python version",
        body: "Your project doesn't build on the default version.",
        primary: "Continue",
      },
      node_lockfile: {
        title: "package-lock.json is out of date",
        body: "Choose how to install Node dependencies.",
        primary: "Continue",
        optionLabels: {
          use_committed: "Keep the committed lockfile",
          ignore_and_resolve:
            "Install from package.json and ignore the lockfile",
        },
      },
      python_extras: {
        title: "Include optional dependencies?",
        body: "Select the optional dependencies to include.",
        primary: "Continue",
      },
      fallback: {
        title: "Choose a build option",
        body: "Select how the build should continue.",
        primary: "Continue",
      },
    },
  },
  warmBanner: (mmss: string) =>
    `The build resumes the moment you answer (${mmss} left).`,
  warmExpiredBanner:
    "The build is pausing and will resume as soon as you answer.",
  parkedBanner:
    "Build paused. Answer any time in the next 7 days; it picks up from where it stopped.",
  parkedExpires: (dateText: string) => `Available until ${dateText}.`,
  stopBuild: "Stop build",
  composerBuildFrozen: "Chat opens when the build finishes.",
  buildInProgressNotice:
    "You can chat again once the build finishes. Answer the question above or stop the build.",
};
