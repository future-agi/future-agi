# Training Externally on RL Environments (Open Reward Standard)

Future AGI exposes locked Simulate environments through an Open Reward Standard HTTP front door so external RL trainers (such as GRPO/PPO loops, Fireworks, or custom training clusters) can roll out episodes against the `train` split and receive reward scores.

## 1. Lock the environment and inspect RL access

Open your environment in **Simulate → Environments**, lock the version you want to train against, and open **Run simulation ▾ → Run from code → Train externally**.

You can also fetch the RL access metadata directly via API:

```bash
curl -sS \
  -H "X-Api-Key: $FI_API_KEY" \
  -H "X-Secret-Key: $FI_SECRET_KEY" \
  "https://api.futureagi.com/simulate/api/rl-access/<environment-id>/"
```

For ready catalogue environments, use `/simulate/api/rl-access/ready/<suite-release-id>/`.

The response returns:
- `lock.base_url`: Open Reward Standard base URL (for example `https://api.futureagi.com/simulate/api/rl/v1`).
- `lock.env_name`: Environment identifier passed to the Open Reward endpoints.
- `lock.train_tasks` and `lock.test_tasks`: Train/test task split counts.

## 2. Mint an `rl_trainer` API key

Click **Mint RL trainer key** inside the **Train externally** tab (or call `POST /accounts/key/generate_secret_key/` with `{"key_name": "my-trainer", "type": "rl_trainer", "environment_id": "<environment-id>"}`).

An `rl_trainer` key is scoped to RL training routes and can only roll out episodes on the `train` split (never `test`).

## 3. Run an Open Reward client loop

```python
import os
import requests

BASE = "https://api.futureagi.com/simulate/api/rl/v1"
ENV_NAME = "<env-name>"
HEADERS = {
    "X-Api-Key": os.environ["FI_RL_API_KEY"],
    "X-Secret-Key": os.environ["FI_RL_SECRET_KEY"],
}

# List train-split tasks
tasks = requests.get(
    f"{BASE}/environments/{ENV_NAME}/tasks",
    params={"split": "train"},
    headers=HEADERS,
    timeout=30,
).json()

# Open a session for a task
session = requests.post(
    f"{BASE}/environments/{ENV_NAME}/sessions",
    json={"task_id": tasks["tasks"][0]["id"], "split": "train"},
    headers=HEADERS,
    timeout=30,
).json()
session_id = session["session_id"]

# Call tools during the rollout
requests.post(
    f"{BASE}/sessions/{session_id}/tools/call",
    json={"name": session["tools"][0]["name"], "arguments": {}},
    headers=HEADERS,
    timeout=30,
)

# Finish and read the episode reward
result = requests.post(
    f"{BASE}/sessions/{session_id}/finish",
    headers=HEADERS,
    timeout=30,
).json()
print("reward:", result.get("reward"))
```

## 4. Checkpoints and deployment ownership

- **Your external trainer** owns model weights, optimizer state, checkpoints, and production deployment of the trained model.
- **Future AGI** hosts the locked environment, executes tool calls inside the sandbox, enforces train/test split isolation, and computes episode rewards.
