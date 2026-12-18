"""Reward definition constants shared across RL services without circular imports."""

# As agent-learning-kit ``fi/alk/harness/terminal_verdict.py`` defines them (the web backend does
# not ship that package): ``reward_for`` gives 1 to passed, 0 to failed and None to anything else,
# and every reward names the definition that scored it.
REWARD_DEFINITION = "futureagi.reward.v2"
# The definitions whose verdicts this mapping turns into rewards. v2 (TH-12811) changed only which
# off-script trials are graded, not what a verdict earns, so a receipt ALK stamped v1 keeps its reward.
KNOWN_REWARD_DEFINITIONS = frozenset({"futureagi.reward.v1", REWARD_DEFINITION})

# The optional weighted reward a session may ask for, by definition id, as agent-learning-kit
# ``fi/alk/harness/reward_weighting.py`` defines it (the web backend does not ship that package).
WEIGHTED_REWARD_V1 = "futureagi.reward.weighted_subgoals.v1"
KNOWN_WEIGHTED_REWARDS = frozenset({WEIGHTED_REWARD_V1})
WEIGHTED_REWARD_HEADER = "X-FI-Weighted-Reward"
WEIGHTED_REWARD_KEY = "weighted_reward"
