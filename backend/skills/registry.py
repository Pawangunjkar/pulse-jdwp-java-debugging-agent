"""Hot-reloadable debugging skills stored as Markdown.

Frontmatter keys: id, name, description, domain, triggers (comma separated),
evidence (read-only appserver-mcp tools to run before live capture, `|` separated),
and playbook (the matching appserver-mcp prompt). The body is the instruction text
given to the LLM.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

SKILLS_DIR = Path(__file__).resolve().parent

# Only read-only diagnostics may be named in a skill; anything else is ignored.
EVIDENCE_TOOLS = (
    "appserver_exception_summary",
    "appserver_health_signals",
    "appserver_list_deployments",
    "appserver_datasources",
    "jvm_thread_dump",
    "jvm_hot_threads",
    "jvm_heap_summary",
    "jvm_gc_stats",
)


def _evidence(raw: str) -> list[str]:
    return [item.strip() for item in raw.split("|") if item.strip() in EVIDENCE_TOOLS]

FRONT = re.compile(r"^---\n(.*?)\n---\n(.*)$", re.S)


def _split(text: str) -> tuple[dict[str, str], str]:
    match = FRONT.match(text.strip() + "\n" if not text.endswith("\n") else text)
    meta: dict[str, str] = {}
    body = text
    if match:
        body = match.group(2).strip()
        for line in match.group(1).splitlines():
            if ":" in line:
                key, value = line.split(":", 1)
                meta[key.strip()] = value.strip()
    return meta, body


def list_skills() -> list[dict[str, Any]]:
    skills = []
    for path in sorted(SKILLS_DIR.glob("*.md")):
        meta, body = _split(path.read_text(encoding="utf-8"))
        skills.append(
            {
                "id": meta.get("id", path.stem),
                "name": meta.get("name", path.stem),
                "description": meta.get("description", ""),
                "domain": meta.get("domain", "Core JVM"),
                "triggerPatterns": [item.strip() for item in meta.get("triggers", "").split(",") if item.strip()],
                "systemInstructions": body,
                "evidenceTools": _evidence(meta.get("evidence", "")),
                "playbook": meta.get("playbook", ""),
                # The console still shows this field; it now lists the evidence tools.
                "customCommands": _evidence(meta.get("evidence", "")),
            }
        )
    return skills


def get_skill(skill_id: str) -> dict[str, Any] | None:
    return next((skill for skill in list_skills() if skill["id"] == skill_id), None)


def save_skill(payload: dict[str, Any]) -> dict[str, Any]:
    skill_id = re.sub(r"[^a-z0-9-]", "-", str(payload["id"]).lower()).strip("-")
    if not skill_id:
        raise ValueError("Skill id is empty")

    def one_line(value: Any) -> str:
        # A newline in a frontmatter value would let the text add its own keys.
        return " ".join(str(value or "").split())

    triggers = ",".join(one_line(t) for t in payload.get("triggerPatterns") or [] if one_line(t))
    evidence = "|".join(_evidence("|".join(payload.get("evidenceTools") or payload.get("customCommands") or [])))
    playbook = re.sub(r"[^a-z0-9_]", "", str(payload.get("playbook") or "").lower())
    text = (
        f"---\nid: {skill_id}\nname: {one_line(payload.get('name') or skill_id)}\n"
        f"description: {one_line(payload.get('description'))}\n"
        f"domain: {one_line(payload.get('domain') or 'Core JVM')}\n"
        f"triggers: {triggers}\nevidence: {evidence}\nplaybook: {playbook}\n---\n\n"
        f"{payload.get('systemInstructions', '')}\n"
    )
    (SKILLS_DIR / f"{skill_id}.md").write_text(text, encoding="utf-8")
    skill = get_skill(skill_id)
    if skill is None:
        raise RuntimeError(f"Skill {skill_id} was not saved")
    return skill


def delete_skill(skill_id: str) -> bool:
    # Only plain ids: a `..\\` in the URL must not reach files outside this folder.
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", skill_id or ""):
        return False
    path = SKILLS_DIR / f"{skill_id}.md"
    if not path.is_file():
        return False
    path.unlink()
    return True


def match_skills(stack: str, selected: list[str]) -> list[dict[str, Any]]:
    chosen = []
    for skill in list_skills():
        if skill["id"] in selected:
            chosen.append(skill)
            continue
        if any(pattern and pattern in stack for pattern in skill["triggerPatterns"]):
            chosen.append(skill)
    return chosen
