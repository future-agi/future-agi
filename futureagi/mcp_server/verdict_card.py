"""Static, sandboxed MCP Apps view and its non-visual fallback."""

from pathlib import Path

TOOL = "get_skill_release_verdict"
URI = "ui://skills/release.html"
MIME = "text/html;profile=mcp-app"


def html() -> str:
    return Path(__file__).with_name("release.html").read_text(encoding="utf-8")


def summary(data: dict) -> str:
    move = data["comparison"]
    verdict = move["verdict"].replace("_", " ") if move else "no evaluation data"
    version = data["current_version"]
    candidate = data["candidate"]
    return (
        f"{data['name']} · {data['label']} · revision {data['release_revision']}\n"
        f"Current: {version or 'unassigned'} · Candidate: {candidate['version'] if candidate else 'none'}\n"
        f"Latest move (24h): {verdict}"
        + (" (partial coverage)" if move and move["truncated"] else "")
        + (". Review required." if data["protected"] else ".")
    )
