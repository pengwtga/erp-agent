"""Load declarative skills (procedure only; runtime guards still apply)."""
import pathlib
import re

SKILLS_DIR = pathlib.Path(__file__).resolve().parent.parent / "skills"


def _parse(text):
    if not text.startswith("---"):
        return {}, text
    _, front, body = text.split("---", 2)
    meta = {}
    for line in front.strip().splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta, body.strip()


def load_skills():
    skills = {}
    for path in SKILLS_DIR.glob("*/SKILL.md"):
        meta, body = _parse(path.read_text())
        name = meta.get("name") or path.parent.name
        skills[name] = {"meta": meta, "body": body, "path": path}
    return skills


def select_skill(message):
    """Cheap keyword router; production would use an intent classifier."""
    lower = (message or "").lower()
    for name, skill in load_skills().items():
        keys = [k.strip() for k in re.split(r"[,、]", skill["meta"].get("when_to_use", "")) if k.strip()]
        if any(k.lower() in lower for k in keys):
            return name
    return None


def system_with_skill(base, message):
    name = select_skill(message)
    if not name:
        return base
    skill = load_skills()[name]
    return base + "\n\n## Active skill: %s\n%s" % (name, skill["body"])
