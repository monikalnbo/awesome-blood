#!/usr/bin/env python3
"""Validate index.yaml: schema, categories, duplicates, README sync."""
import re, sys
from pathlib import Path
import yaml
# compat.yaml is tens of MB after the full ladder sweep; C loader keeps render/validate fast.
yaml.safe_load = lambda t: yaml.load(t, Loader=yaml.CSafeLoader)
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
    contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    # Featured-spot contact must stay lnbo@muse.ai (maintainer decision
    # 2026-12-28); fail CI if the old QQ address creeps back anywhere.
    for label, text in (("README.md", readme), ("README.zh-CN.md", readme_zh),
                        ("CONTRIBUTING.md", contributing)):
        if "2725854295@qq.com" in text:
            errors.append(f"{label}: old contact email 2725854295@qq.com must be lnbo@muse.ai")
        if "lnbo@muse.ai" not in text:
            errors.append(f"{label}: contact email lnbo@muse.ai missing")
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
        for bound in ("min_blood_version", "max_blood_version"):
            v = pkg.get(bound)
            if v != "unknown" and not re.fullmatch(r"0\.0\.\d+", str(v)):
                errors.append(f"{name}: {bound} must be 'unknown' or 0.0.x, got {v!r}")
        lo, hi = pkg.get("min_blood_version"), pkg.get("max_blood_version")
        if all(isinstance(x, str) and re.fullmatch(r"0\.0\.\d+", x) for x in (lo, hi)) \
                and int(lo.rsplit(".", 1)[1]) > int(hi.rsplit(".", 1)[1]):
            errors.append(f"{name}: min_blood_version {lo} > max_blood_version {hi}")
        tv = pkg.get("tested_blood_version")
        if tv is not None and not re.fullmatch(r"0\.0\.\d+", str(tv)):
            errors.append(f"{name}: tested_blood_version malformed {tv!r}")
        desc = pkg.get("description") or ""
        if "\n" in desc or "\\n" in desc: errors.append(f"{name}: description contains newline bleed")
        desc_zh = pkg.get("description_zh") or ""
        if "\n" in desc_zh or "\\n" in desc_zh: errors.append(f"{name}: description_zh contains newline bleed")
        # A filled translation must actually land in the Chinese README;
        # an empty one is reported below (new entries await translation),
        # never silently treated as translated.
        if desc_zh and desc_zh not in readme_zh:
            errors.append(f"{name}: description_zh missing from README.zh-CN.md")
        if "verified" in pkg and not isinstance(pkg["verified"], bool):
            errors.append(f"{name}: verified must be a bool, got {pkg['verified']!r}")
    for label, text in (("README.md", readme), ("README.zh-CN.md", readme_zh)):
        for line in text.splitlines():
            if line.startswith("-  -"): errors.append(f"{label}: nameless entry row: {line[:80]}")
    if index.get("total_entries") != len(seen):
        errors.append("total_entries does not match packages count")
    # Watchlist: unproven repos held outside the official total.
    watch = index.get("watchlist", [])
    if index.get("watchlist_total") != len(watch):
        errors.append("watchlist_total does not match watchlist count")
    pkg_repos = {e.get("repo", "").lower() for e in index.get("packages", [])}
    for e in watch:
        name = e.get("name", "?")
        if e.get("watchlist_reason") not in ("empty-repo", "no-blood-code/ecosystem-adjacent"):
            errors.append(f"watchlist {name}: bad watchlist_reason {e.get('watchlist_reason')!r}")
        if e.get("repo", "").lower() in pkg_repos:
            errors.append(f"watchlist {name}: also present in packages")
        if e.get("verified") is not False:
            errors.append(f"watchlist {name}: must stay verified: false until promoted")
        for label, text in (("README.md", readme), ("README.zh-CN.md", readme_zh)):
            if e.get("repo") not in text:
                errors.append(f"watchlist {name}: repo URL missing from {label}")
    # compat.yaml: measured verdicts only, schema-checked when present.
    compat_path = ROOT / "compat.yaml"
    if compat_path.exists():
        compat = yaml.safe_load(compat_path.read_text(encoding="utf-8")) or {}
        results = compat.get("results", [])
        if compat.get("total_probed") != len(results):
            errors.append("compat.yaml total_probed does not match results count")
        for r in results:
            if r.get("verdict") not in ("pass", "fail", "error", "infra-error", "skip"):
                errors.append(f"compat {r.get('repo')}: bad verdict {r.get('verdict')!r}")
            for field in ("repo", "blood_version", "checked_at", "head_sha", "source", "probe_runner"):
                if field not in r:
                    errors.append(f"compat {r.get('repo')}: missing {field}")
            # Root-cause rule: no error downgrading. Every non-pass
            # verdict carries error_category + suggested_fix; stale
            # must match the doc's current Blood version; subdir
            # verdicts must declare their scope.
            if r.get("verdict") != "pass":
                for field in ("error_category", "suggested_fix"):
                    if not r.get(field):
                        errors.append(f"compat {r.get('repo')}: missing {field}")
            if r.get("stale") != (r.get("blood_version") != compat.get("blood_version")):
                errors.append(f"compat {r.get('repo')}: stale flag inconsistent")
            expect_scope = f"subdir:{r['subdir']}" if r.get("subdir") else "repo-root"
            if r.get("scope") != expect_scope:
                errors.append(f"compat {r.get('repo')}: scope {r.get('scope')!r} != {expect_scope!r}")
            # samansalari fields (#4790): lockfile state, whether the
            # compiler reached source checking, OS/arch, executed test
            # count (null when unmeasured, never invented). Legacy and
            # Akash-feed records carry unknown/null honestly.
            if r.get("lockfile_state") not in ("original", "regenerated", "updated", "update-failed", "none", "unknown"):
                errors.append(f"compat {r.get('repo')}: bad lockfile_state {r.get('lockfile_state')!r}")
            if r.get("mode") not in ("as-shipped", "lock-updated", "upgrade-trial"):
                errors.append(f"compat {r.get('repo')}: bad mode {r.get('mode')!r}")
            if r.get("mode") == "lock-updated" and r.get("lockfile_state") not in ("updated", "update-failed", "none", "original"):
                errors.append(f"compat {r.get('repo')}: lock-updated lockfile_state must be updated/update-failed/none/original")
            if r.get("mode") == "upgrade-trial" and r.get("lockfile_state") not in ("regenerated", "none"):
                errors.append(f"compat {r.get('repo')}: upgrade-trial lockfile_state must be regenerated/none")
            if not isinstance(r.get("reached_source_check"), bool):
                errors.append(f"compat {r.get('repo')}: reached_source_check must be bool")
            if r.get("verdict") == "pass" and r.get("reached_source_check") is not True:
                errors.append(f"compat {r.get('repo')}: pass without reached_source_check")
            if not isinstance(r.get("os_arch"), str) or not r.get("os_arch"):
                errors.append(f"compat {r.get('repo')}: os_arch missing")
            etc = r.get("executed_test_count")
            if etc is not None and (not isinstance(etc, int) or isinstance(etc, bool) or etc < 0):
                errors.append(f"compat {r.get('repo')}: executed_test_count must be null or non-negative int")
            if etc is not None and "test" not in str(r.get("command", "")):
                errors.append(f"compat {r.get('repo')}: executed_test_count without a test command")
            if r.get("verdict") != "pass" and r.get("failure_stage") not in (
                    "dependency-resolution", "compiler", "manifest", "probe"):
                errors.append(f"compat {r.get('repo')}: bad failure_stage {r.get('failure_stage')!r}")
        # Observations retained per scope key; duplicates are an error,
        # a different scope is a different observation.
        obs_keys = [(str(r.get("repo", "")).lower(), r.get("head_sha", ""),
                     r.get("blood_version", ""), r.get("command", "blood check"),
                     r.get("subdir", ""), r.get("probe_runner", ""),
                     r.get("lockfile_state", "unknown")) for r in results]
        if len(obs_keys) != len(set(obs_keys)):
            errors.append("compat.yaml duplicate observation keys")
        # Tested support windows (ladder): measured bounds only, kept
        # separate from index.yaml's declared window. Unmeasured bound
        # is 'unknown'; min must not exceed max; one window per repo.
        win_repos = set()
        for w in compat.get("tested_windows", []):
            repo = str(w.get("repo", "")).lower()
            if repo in win_repos:
                errors.append(f"compat tested_windows duplicate repo {repo}")
            win_repos.add(repo)
            for bound in ("tested_min_blood_version",
                          "tested_max_blood_version"):
                v = w.get(bound)
                if v != "unknown" and not re.fullmatch(r"0\.0\.\d+", str(v)):
                    errors.append(f"compat {repo}: {bound} must be "
                                  f"'unknown' or 0.0.x, got {v!r}")
            lo, hi = (w.get("tested_min_blood_version"),
                      w.get("tested_max_blood_version"))
            if all(isinstance(x, str) and re.fullmatch(r"0\.0\.\d+", x)
                   for x in (lo, hi)) and \
                    int(lo.rsplit(".", 1)[1]) > int(hi.rsplit(".", 1)[1]):
                errors.append(f"compat {repo}: tested min {lo} > tested max {hi}")
            if not isinstance(w.get("window_complete"), bool):
                errors.append(f"compat {repo}: window_complete must be bool")
            if w.get("window_source") not in ("declared", "tested", "unknown"):
                errors.append(f"compat {repo}: window_source must be declared/tested/unknown, got {w.get('window_source')!r}")
            if w.get("window_source") == "declared" and \
                    w.get("declared_min_blood_version", "unknown") == "unknown" and \
                    w.get("declared_max_blood_version", "unknown") == "unknown":
                errors.append(f"compat {repo}: window_source=declared but no declared bound")
            if w.get("all_versions_fail") and w.get("window_source") == "tested":
                errors.append(f"compat {repo}: all_versions_fail cannot have window_source=tested")
            for flag in ("all_versions_fail", "measured_all_fail"):
                if flag in w and not isinstance(w.get(flag), bool):
                    errors.append(f"compat {repo}: {flag} must be bool")
            if w.get("all_versions_fail"):
                # Only a full ladder (top..floor) with no pass earns it.
                mv = set(w.get("measured_versions") or [])
                need = {f"0.0.{n}" for n in range(21, 31)}
                if not need <= mv:
                    errors.append(f"compat {repo}: all_versions_fail without full ladder measured {sorted(mv)}")
                if lo != "unknown" or hi != "unknown":
                    errors.append(f"compat {repo}: all_versions_fail but tested bounds {lo}-{hi}")
                if not w.get("measured_all_fail"):
                    errors.append(f"compat {repo}: all_versions_fail without measured_all_fail")
        # No ||true-style downgrading anywhere in CI: failures stay red.
        for wf in (ROOT / ".github/workflows").glob("*.yml"):
            text = wf.read_text(encoding="utf-8")
            for bad in ("|| true", "continue-on-error: true", "set +e"):
                if bad in text:
                    errors.append(f"{wf.name}: forbidden error downgrade {bad!r}")
    for label, text, needle in (
            ("README.md", readme, "## CI verification"),
            ("README.zh-CN.md", readme_zh, "## CI 校验"),
            ("README.md", readme, "Watchlist (empty / awaiting evidence)"),
            ("README.zh-CN.md", readme_zh, "空仓 / 待观望")):
        if needle not in text:
            errors.append(f"{label}: missing section {needle}")
    # English and Chinese READMEs render the same entries: the category
    # sections must carry identical entry-row counts.
    def entry_rows(text, start, end):
        try: section = text[text.index(start):text.index(end)]
        except ValueError: return -1
        return sum(1 for line in section.splitlines() if line.startswith("- ["))
    rows_en = entry_rows(readme, "## Official packages", "## Early launch incentive")
    rows_zh = entry_rows(readme_zh, "## 官方包", "## 前期启动激励")
    expected_rows = len(seen) + len(watch)
    if rows_en != expected_rows or rows_zh != expected_rows:
        errors.append(f"README entry rows en={rows_en} zh={rows_zh} != packages+watchlist {expected_rows}")
    untranslated = sum(1 for p in index.get("packages", [])
                       if p.get("description") and not p.get("description_zh"))
    unverified = sum(1 for p in index.get("packages", []) if p.get("verified") is False)
    described = sum(1 for p in index.get("packages", []) if p.get("description"))
    print(f"description_zh coverage: {described-untranslated}/{described} translated, "
          f"{untranslated} awaiting translation; unverified entries: {unverified}")
    if errors:
        print("index validation FAILED:"); [print(f"  - {e}") for e in errors[:30]]; return 1
    print(f"index validation OK: {len(seen)} packages, {len(watch)} watchlist, {len(categories)} categories")
    return 0
if __name__ == "__main__":
    sys.exit(main())
