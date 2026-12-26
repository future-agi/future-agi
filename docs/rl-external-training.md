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

Click **Mint RL trainer key** inside the **Train externally** tab (or call `POST /accounts/key/generate_secret_key/` with `{"key_name": "my-trainer", "type": "rl_trainer", "simulation_environment_id": "<environment-id>"}`).

An `rl_trainer` key is scoped to RL training routes and can only roll out episodes on the `train` split (never `test`).

## 3. Run an Open Reward client loop

The Open Reward routes are session based: `create_session` returns a session ID as a server-sent event, every later call carries it in `X-Session-ID` together with the environment name in `X-Deployment`, and the terminal tool call ends with an `end` event whose `output.reward` is the episode reward.

```python
import json
import os
import time
import requests

BASE = "https://api.futureagi.com/simulate/api/rl/v1"
ENV_NAME = "<env-name>"
AUTH = {
    "X-Api-Key": os.environ["FI_RL_API_KEY"],
    "X-Secret-Key": os.environ["FI_RL_SECRET_KEY"],
}


def parse_sse(response: requests.Response) -> dict[str, str]:
    events: dict[str, str] = {}
    event_name = ""
    for line in response.text.splitlines():
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:") and event_name:
            events[event_name] = line[5:].strip()
    return events


# 1. Open a session (SSE returns task_id as the session ID)
open_resp = requests.post(
    f"{BASE}/create_session",
    headers={**AUTH, "X-Deployment": ENV_NAME, "Accept": "text/event-stream"},
    timeout=30,
)
open_resp.raise_for_status()
session_id = parse_sse(open_resp)["task_id"]
SESSION_HEADERS = {**AUTH, "X-Deployment": ENV_NAME, "X-Session-ID": session_id}

try:
    # 2. List train-split tasks (test split is refused)
    tasks_resp = requests.post(
        f"{BASE}/tasks",
        json={"split": "train"},
        headers=SESSION_HEADERS,
        timeout=30,
    )
    tasks_resp.raise_for_status()
    print("train tasks:", tasks_resp.json()["tasks"])

    # 3. Start an episode on train task 0 (retry while sandbox is starting)
    for _ in range(10):
        created = requests.post(
            f"{BASE}/create",
            json={"split": "train", "index": 0},
            headers=SESSION_HEADERS,
            timeout=60,
        )
        if created.status_code == 503 and created.headers.get("X-Backend-State") == "starting":
            time.sleep(2)
            continue
        created.raise_for_status()
        break

    # 4. Inspect tools and call a tool (SSE end event carries output.reward)
    tools = requests.get(f"{BASE}/task_tools", headers=SESSION_HEADERS, timeout=30).json()
    terminal_tool = tools["terminal_tool"]["name"]
    end_resp = requests.post(
        f"{BASE}/call",
        json={"name": terminal_tool, "input": {}},
        headers={**SESSION_HEADERS, "Accept": "text/event-stream"},
        timeout=60,
    )
    end_resp.raise_for_status()
    end_event = json.loads(parse_sse(end_resp)["end"])
    print("reward:", end_event["output"]["reward"])
finally:
    # 5. Release the episode and close the session
    requests.post(f"{BASE}/delete", headers=SESSION_HEADERS, timeout=30)
    requests.post(f"{BASE}/delete_session", headers=SESSION_HEADERS, timeout=30)
```

## 4. Checkpoints and deployment ownership

- **Your external trainer** owns model weights, optimizer state, checkpoints, and production deployment of the trained model.
- **Future AGI** hosts the locked environment, executes tool calls inside the sandbox, enforces train/test split isolation, and computes episode rewards.
