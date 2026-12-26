"""Reward definition constants shared across RL services without circular imports."""

# As agent-learning-kit ``fi/alk/harness/terminal_verdict.py`` defines them (the web backend does
# not ship that package): ``reward_for`` gives 1 to passed, 0 to failed and None to anything else,
# and every reward names the definition that scored it.
# v3 scores agent-domain errored trials with policy calls as 0.0 and leaves all-not_applicable or
# proof-withheld passes ungraded (None with code ``no_score`` or ``inconclusive``).
REWARD_DEFINITION = "futureagi.reward.v3"
# The definitions whose verdicts this mapping turns into rewards. Prior v1/v2 receipts remain
# accepted so they are scored under v3's receipt_reward rules rather than rejected.
KNOWN_REWARD_DEFINITIONS = frozenset(
    {"futureagi.reward.v1", "futureagi.reward.v2", REWARD_DEFINITION}
)

# The optional weighted reward a session may ask for, by definition id, as agent-learning-kit
# ``fi/alk/harness/reward_weighting.py`` defines it (the web backend does not ship that package).
WEIGHTED_REWARD_V1 = "futureagi.reward.weighted_subgoals.v1"
KNOWN_WEIGHTED_REWARDS = frozenset({WEIGHTED_REWARD_V1})
WEIGHTED_REWARD_HEADER = "X-FI-Weighted-Reward"
WEIGHTED_REWARD_KEY = "weighted_reward"
