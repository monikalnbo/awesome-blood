#!/usr/bin/env python3
"""Validate index.yaml: schema, categories, duplicates, README sync."""
import re, sys
from pathlib import Path
import yaml
ROOT = Path(__file__).resolve().parent.parent
URL_RE = re.compile(r"^https://[^\s)]+$")
def main() -> int:
    errors = []
    try:
        index = yaml.safe_load((ROOT / "index.yaml").read_text(encoding="utf-8"))
    except Exception as e:
        print(f"index.yaml is not valid YAML: {e}"); return 1
    categories = set(index.get("categories", []))
    if not categories: errors.append("categories is empty")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    readme_zh = (ROOT / "README.zh-CN.md").read_text(encoding="utf-8")
    seen = set()
    for pkg in index.get("packages", []):
        name = pkg.get("name", "?")
        for field in ("name", "repo", "category", "author", "sources"):
            if field not in pkg: errors.append(f"{name}: missing field {field}")
        key = (name.lower(), pkg.get("repo", "").lower())
        if key in seen: errors.append(f"{name}: duplicate entry")
        seen.add(key)
        if pkg.get("category") not in categories:
            errors.append(f"{name}: unknown category {pkg.get('category')!r}")
        repo = pkg.get("repo", "")
        if not URL_RE.match(repo): errors.append(f"{name}: malformed repo URL {repo!r}")
        if repo and repo not in readme: errors.append(f"{name}: repo URL missing from README.md")
        if repo and repo not in readme_zh: errors.append(f"{name}: repo URL missing from README.zh-CN.md")
        if "stars" in pkg and (not isinstance(pkg["stars"], int)
                               or isinstance(pkg["stars"], bool) or pkg["stars"] < 0):
            errors.append(f"{name}: stars must be a non-negative int, got {pkg['stars']!r}")
        bv = pkg.get("blood_versions")
        if not isinstance(bv, list) or not bv or any(
                v != "unknown" and not re.fullmatch(r"0\.0\.\d+", str(v)) for v in bv):
            errors.append(f"{name}: blood_versions must be a non-empty list of "
                          f"0.0.x versions or 'unknown', got {bv!r}")
        tv = pkg.get("tested_blood_version")
        if tv is not None and not re.fullmatch(r"0\.0\.\d+", str(tv)):
            errors.append(f"{name}: tested_blood_version malformed {tv!r}")
        desc = pkg.get("description") or ""
        if "\n" in desc or "\\n" in desc: errors.append(f"{name}: description contains newline bleed")
    for label, text in (("README.md", readme), ("README.zh-CN.md", readme_zh)):
        for line in text.splitlines():
            if line.startswith("-  -"): errors.append(f"{label}: nameless entry row: {line[:80]}")
    if index.get("total_entries") != len(seen):
        errors.append("total_entries does not match packages count")
    if errors:
        print("index validation FAILED:"); [print(f"  - {e}") for e in errors[:30]]; return 1
    print(f"index validation OK: {len(seen)} packages, {len(categories)} categories")
    return 0
if __name__ == "__main__":
    sys.exit(main())
