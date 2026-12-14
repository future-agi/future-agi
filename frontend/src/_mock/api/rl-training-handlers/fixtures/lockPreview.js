// Real shape: HarnessLockPreview (locked_versions.lock_preview on dev). The handler adds
// the default pair's ids from the real versions read, and the refusal while locked.
const MIN_TEST = 4;

export const lockPreviewFixture = {
  full: {
    proved: true,
    can_lock: true,
    refusal: null,
    train: 12,
    test: 4,
    test_target: 4,
    ready_release: null,
    comparable_with_ready: null,
  },
  // Too few test scenarios (D9).
  empty: {
    proved: true,
    can_lock: false,
    refusal: {
      code: "lock_too_few_test",
      message: `Add scenarios to lock: a test split needs at least ${MIN_TEST}.`,
    },
    train: 9,
    test: 2,
    test_target: null,
    ready_release: null,
    comparable_with_ready: null,
  },
  // A ready-made environment's refusal: adding scenarios can't help.
  ready: {
    proved: true,
    can_lock: false,
    refusal: {
      code: "lock_too_few_ready_test",
      message: `Only 3 of the ready environment's test scenarios can be scored with this agent, and a test split needs at least ${MIN_TEST}, so it can't be locked.`,
    },
    train: 20,
    test: 3,
    test_target: 6,
    ready_release: {
      id: "3f2a1b0c-9d8e-4f7a-8b6c-5d4e3f2a1b0c",
      name: "Airline Rebooking (ready)",
      train: 20,
      test: 6,
    },
    comparable_with_ready: false,
  },
  long: {
    proved: true,
    can_lock: true,
    refusal: null,
    train: 10_400,
    test: 2_600,
    test_target: 2_600,
    ready_release: null,
    comparable_with_ready: null,
  },
};
