#!/usr/bin/env python3
"""CI verification probe: measured `blood check` verdicts for a prioritised
subset of the index, written to compat.yaml (declared versions stay in
index.yaml; measured verdicts live here and are never inferred).

Selection (daily cap 1000, in priority order; --full selects every
non-official, non-watchlist entry, unmeasured first, then incomplete
windows, then stars):
  Tier A - mandatory: maintainer's five packages, lestercrafton six,
           trash-boy/vein, Zul-Qarnain/blood-instructor.
  Tier B - entries with an explicitly declared Blood version.
  Tier C - verified entries by stars, filtered at selection time via the
           GitHub API to repos that ship a root package.blood and were
           pushed within the last 180 days (skipped without a token).
Official packages sharing anomalyco/blood and watchlist entries are excluded.

Two reporting modes (samansalari's suggestion, anomalyco/blood#4790):
  as-shipped    - published lockfile untouched; dependency-resolution
                  failures reported separately from compiler rejections
                  (failure_stage + reached_source_check).
  upgrade-trial - disposable checkout: `blood pkg update`, lockfile diff
                  recorded, then blood check + blood test (+ blood build
                  for binary entry points). A second verdict; it never
                  overwrites the as-shipped one. Run for Tier A and for
                  as-shipped dependency-resolution failures.
Observations are retained keyed by (repo, head_sha, blood_version,
command, subdir, probe_runner, lockfile_state) per lestercrafton's
schema suggestion: one scope's conclusion never overwrites another's.

Version ladder (maintainer, 2027-01-02): every selected repo rotates
through CI versions from the newest Blood downwards (0.0.30, 0.0.29,
... floor 0.0.21 or the entry's declared min, whichever is higher) to
measure BOTH support bounds: the first pass going down is the tested
maximum supported version; continuing down, the last pass before the
first fail is the tested minimum supported version. Cost cap: at most
BLOOD_LADDER_MAX_NEW (default 6; full sweep sets 10 so the whole
ladder is measured in one run) newly measured versions per repo per
run; observations already recorded for the same head_sha are reused
(not re-measured), so an unfinished bracket resumes next run instead
of restarting.

Lock handling (maintainer, 2027-01-02: test against the matching
version, drop the repo's locked version first): the ladder's primary
verdict per version is mode=lock-updated -- in a disposable copy,
`blood pkg update` with that version's binary regenerates the
lockfile, then `blood check` measures the source itself instead of
being blocked by a stale lock (lock-version-mismatch was 680
as-shipped failures). A pkg-update failure (e.g. caps authority
requirements) is root-cause classified, never downgraded. The
as-shipped verdict (published lockfile untouched) is kept as a
secondary record at the ladder top; the two modes are separate
observations and never overwrite each other. upgrade-trial
(check+test+build) still runs at the ladder top under the existing
Tier A / dependency-resolution rule.

Tested bounds land in compat.yaml `tested_windows` (from the
lock-updated ladder), kept separate from the declared min/max window
in index.yaml -- measured is never written as declared.
`all_versions_fail: true` is set only when the ladder was measured
in full (top down to floor) and every version failed;
`measured_all_fail: true` means every version measured SO FAR failed
but the ladder is not finished -- the two are never conflated.

Usage:
  probe_compat.py --select [--limit 1000|--full]          # print selected repos JSON
  probe_compat.py --shard 0/10 --out shard.yaml   # probe one shard
  probe_compat.py --probe owner/repo [...] --out compat.yaml
  probe_compat.py --merge shard*.yaml --out compat.yaml
Env: BLOOD_VERSION ladder top (default 0.0.30),
     BLOOD_BIN_DIR dir with <version>/blood binaries, or
     BLOOD_BINS "0.0.30=/path,0.0.29=/path", or BLOOD_BIN single binary
     (ladder then covers only BLOOD_VERSION),
     BLOOD_LADDER_FLOOR (default 0.0.21),
     BLOOD_LADDER_MAX_NEW (default 6),
     GITHUB_TOKEN for Tier C API filtering, RUN_URL for provenance.
"""
import argparse, concurrent.futures, datetime, difflib, json, os, platform, re, shutil, subprocess, sys, tempfile, time, urllib.request
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parent.parent
MANDATORY = [
    "monikalnbo/blood-kit", "monikalnbo/blood-graphics", "monikalnbo/blood-net",
    "monikalnbo/blood-agent", "monikalnbo/blood-pip",
    "lestercrafton/blood-cassette", "lestercrafton/blood-mcp-http",
    "lestercrafton/blood-preflight", "lestercrafton/blood-scrub",
    "lestercrafton/blood-meter", "lestercrafton/blood-route",
    "trash-boy/vein", "Zul-Qarnain/blood-instructor",
]
AKASH_FEED = "https://awesome-blood.pages.dev/data/compat.json"
AKASH_SOURCE = "AkashPriyadarshii/awesome-blood (CC0 feed: awesome-blood.pages.dev/data/compat.json)"
OWN_SOURCE = "monikalnbo/awesome-blood (scripts/probe_compat.py)"
REAL = ("pass", "fail")  # infra-error/skip/error never overwrite a real verdict
GH = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/?$")

# --- Root-cause error taxonomy -------------------------------------------
# Principle (maintainer, 2026-12-29): never downgrade an error with
# ||true / catch-and-continue. Either fix the cause in the probe and
# re-measure, or record the root cause with an actionable suggested_fix.
# Repo-side configuration errors are a real `fail`, not a vague
# infra-error; `error` is reserved for probe-side failures that survive
# retries (network, timeout after extension).
ERROR_CATEGORIES = {
    "timeout": "blood check exceeded the time budget even after one extended retry; profile the slowest module or split the package",
    "dependency-conflict": "resolve conflicting dependency sources in package.blood/package.lock (one source per dependency), then re-run `blood pkg update`",
    "dependency-fetch-failed": "a dependency could not be fetched; check the dependency ref/URL exists and is public, then re-run `blood pkg fetch`",
    "workspace-config": "fix workspace.blood members: every path dependency must be a workspace member (or use a registry/git source instead)",
    "lock-version-mismatch": "package.lock pins exceed package.blood edges; regenerate the lock with `blood pkg update` on the current toolchain",
    "clone-failed": "repository could not be cloned after retries (network); re-probe later",
    "repo-unavailable": "repository is empty, private, renamed or deleted; push code / make it public / update the index URL",
    "no-package-blood": "no package.blood manifest found; add one at the package root (or the repo is not a Blood package)",
    "no-blood-source": "no .blood files in the tree; push Blood source or the entry belongs on the watchlist",
    "subdir-selection": "check ran in the wrong directory; point the probe at the shallowest package.blood directory",
    "typecheck-failed": "blood check reported type/compile errors; fix the first error in detail and re-run `blood check` locally",
    "probe-exception": "probe itself raised an unhandled exception for this repo (see detail); fix probe_compat.py root cause and re-probe, verdict is error not fail",
    "unknown": "unclassified failure; read detail, fix the first reported error, and extend ERROR_CATEGORIES if it recurs",
}
_PATTERNS = [
    ("timeout", r"timed out|timeout"),
    ("lock-version-mismatch", r"package\.lock.*(exceeds|edge|pin)|lock.*version"),
    ("dependency-conflict", r"conflicting dependency|dependency.*conflict|shadow local workspace"),
    ("workspace-config", r"not a workspace member|workspace\.blood|workspace member"),
    ("dependency-fetch-failed", r"pkg fetch failed|pkg update failed|failed to fetch|could not resolve.*depend"),
    ("repo-unavailable", r"repo-unavailable|repository .*not found|authentication failed|could not read username|empty repository"),
    ("no-package-blood", r"no package\.blood|manifest not found|no manifest"),
    ("clone-failed", r"clone failed|git clone"),
    ("subdir-selection", r"no package\.blood.*subdir|wrong directory"),
]

def classify_error(detail, verdict=""):
    """Map raw error text to (error_category, suggested_fix)."""
    text = (detail or "").lower()
    if "probe-exception:" in text:
        cat = "probe-exception"
    elif "no .blood files" in text:
        cat = "no-blood-source"
    else:
        cat = next((c for c, pat in _PATTERNS if re.search(pat, text)), None)
    if cat is None:
        cat = "typecheck-failed" if verdict == "fail" else "unknown"
    return cat, ERROR_CATEGORIES[cat]

FAILURE_STAGES = {
    "lock-version-mismatch": "dependency-resolution",
    "dependency-conflict": "dependency-resolution",
    "dependency-fetch-failed": "dependency-resolution",
    "workspace-config": "dependency-resolution",
    "typecheck-failed": "compiler",
    "no-package-blood": "manifest",
    "no-blood-source": "manifest",
    "repo-unavailable": "manifest",
    "subdir-selection": "probe",
    "clone-failed": "probe",
    "timeout": "probe",
    "unknown": "compiler",
    "probe-exception": "probe",
}

def observation_key(rec):
    """lestercrafton schema: retain observations per scope; a verdict
    from one (command, subdir, lockfile_state, ...) never overwrites
    another's."""
    return (rec.get("repo", "").lower(), rec.get("head_sha", ""),
            rec.get("blood_version", ""), rec.get("command", "blood check"),
            rec.get("subdir", ""), rec.get("probe_runner", ""),
            rec.get("lockfile_state", "unknown"))

def annotate(rec, current_version):
    """Root-cause fields + freshness tier on every record. A verdict
    measured on an older Blood than current is stale, never presented
    as current; subdir verdicts carry their scope."""
    rec.setdefault("command", "blood check")
    rec.setdefault("mode", "as-shipped")
    # Legacy/Akash records predate these fields: unknown/null, never
    # invented. Own probe records always fill real values.
    rec.setdefault("lockfile_state", "unknown")
    rec.setdefault("os_arch", "unknown")
    rec.setdefault("executed_test_count", None)
    rec["stale"] = rec.get("blood_version") != current_version
    rec["scope"] = f"subdir:{rec['subdir']}" if rec.get("subdir") else "repo-root"
    if rec.get("verdict") == "pass":
        rec.pop("error_category", None); rec.pop("suggested_fix", None)
    else:
        cat, fix = classify_error(
            (rec.get("error_head") or "") + " " + (rec.get("detail") or ""),
            rec.get("verdict", ""))
        # Repo-side config errors are a real fail, not infra fog.
        if rec.get("verdict") in ("infra-error", "skip", "error") and cat in (
                "dependency-conflict", "dependency-fetch-failed",
                "workspace-config", "lock-version-mismatch",
                "no-package-blood", "no-blood-source", "repo-unavailable"):
            rec["verdict"] = "fail"
        rec["error_category"], rec["suggested_fix"] = cat, fix
    # samansalari fields: did the compiler actually reach source
    # checking, and at which stage did it fail? Dependency-resolution
    # failures are reported separately from compiler rejections.
    if rec.get("verdict") == "pass":
        rec["reached_source_check"] = True
        rec.pop("failure_stage", None)
    else:
        cat = rec.get("error_category", "unknown")
        rec["failure_stage"] = FAILURE_STAGES.get(cat, "compiler")
        if "reached_source_check" not in rec:
            text = (rec.get("error_head") or "") + " " + (rec.get("detail") or "")
            rec["reached_source_check"] = cat == "typecheck-failed" or (
                cat == "unknown" and bool(re.search(
                    r"\.blood|refused|rejected|unbound", text)))
    return rec


def full_name(entry):
    m = GH.match(entry.get("repo", ""))
    return m.group(1) if m else None


def api(path):
    req = urllib.request.Request(
        f"https://api.github.com/{path}",
        headers={"User-Agent": "awesome-blood-probe/1.0",
                 "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def tier_c_ok(full):
    """package.blood at root + pushed within 180 days (API evidence)."""
    try:
        meta = api(f"repos/{full}")
        pushed = datetime.datetime.fromisoformat(meta["pushed_at"].replace("Z", "+00:00"))
        if (datetime.datetime.now(datetime.timezone.utc) - pushed).days > 180:
            return False
        branch = meta["default_branch"]
        tree = api(f"repos/{full}/git/trees/{branch}?recursive=1")
        return any(x["path"].endswith("package.blood")
                   for x in tree.get("tree", []))
    except Exception as e:
        if not getattr(tier_c_ok, "_warned", False):
            tier_c_ok._warned = True
            print(f"tier_c_ok first failure {full}: {e}", file=sys.stderr)
        return False


def select(index, limit=1000, full=False):
    pkgs = index.get("packages", [])
    by_full = {}
    for e in pkgs:
        f = full_name(e)
        if f and not e.get("official"):
            by_full.setdefault(f.lower(), (f, e))
    watch = {full_name(e).lower() for e in index.get("watchlist", []) if full_name(e)}
    picked, seen = [], set()
    if full:
        # Full sweep: every non-official, non-watchlist entry.
        # Unmeasured first, then incomplete windows, then stars.
        measured, complete = set(), set()
        cf = ROOT / "compat.yaml"
        if cf.exists():
            doc = yaml.safe_load(cf.read_text(encoding="utf-8")) or {}
            for w in doc.get("tested_windows", []):
                measured.add(w["repo"].lower())
                if w.get("window_complete") or w.get("all_versions_fail"):
                    complete.add(w["repo"].lower())
            measured |= {r["repo"].lower() for r in doc.get("results", [])
                         if r.get("source") == OWN_SOURCE
                         and r.get("verdict") in REAL}
        def rank(fe):
            f, e = fe
            k = f.lower()
            state = 2 if k in complete else (1 if k in measured else 0)
            return (state, -(e.get("stars") or 0))
        for f, e in sorted((fe for fe in by_full.values()
                            if fe[0].lower() not in watch), key=rank):
            picked.append({"repo": f, "tier": "F-full",
                           "declared_min": e.get("min_blood_version", "unknown"),
                           "declared_max": e.get("max_blood_version", "unknown")})
        return picked

    def take(full, tier):
        key = full.lower()
        if key in seen or key in watch or len(picked) >= limit:
            return
        seen.add(key)
        entry = by_full.get(key, (full, {}))[1]
        picked.append({"repo": by_full.get(key, (full, {}))[0], "tier": tier,
                       "declared_min": entry.get("min_blood_version", "unknown"),
                       "declared_max": entry.get("max_blood_version", "unknown")})

    for f in MANDATORY:
        take(f, "A-mandatory")
    for f, e in sorted(by_full.values(), key=lambda x: -(x[1].get("stars") or 0)):
        if (e.get("blood_versions") or ["unknown"]) != ["unknown"]:
            take(f, "B-declared")
    cands = [(f, e) for f, e in by_full.values()
             if e.get("verified") is not False and f.lower() not in seen]
    covered = set()
    cf = ROOT / "compat.yaml"
    if cf.exists():
        doc = yaml.safe_load(cf.read_text(encoding="utf-8")) or {}
        covered = {r["repo"].lower() for r in doc.get("results", [])
                   if r.get("verdict") in REAL}
    # Our probe优先补 Akash 轮换未覆盖的仓库: uncovered first, then stars.
    cands.sort(key=lambda x: (x[0].lower() in covered, -(x[1].get("stars") or 0)))
    use_api = bool(os.environ.get("GITHUB_TOKEN"))
    if use_api:
        pool = cands[:max(320, limit)]  # 2 API calls each
        with concurrent.futures.ThreadPoolExecutor(8) as ex:
            oks = list(ex.map(lambda fe: tier_c_ok(fe[0]), pool))
        filtered = [fe for fe, ok in zip(pool, oks) if ok]
        if filtered:
            rest = [fe for fe in cands[len(pool):]]
            cands = filtered + rest
        else:
            # Actions installation tokens get 403 on other repos' API;
            # fall back to verified+uncovered+stars and let the probe
            # itself record package.blood evidence (has_package_blood).
            print("tier C API filter unavailable; falling back to "
                  "verified/uncovered/stars", file=sys.stderr)
            use_api = False
    for f, e in cands:
        if len(picked) >= limit:
            break
        take(f, "C-package-blood-active" if use_api else "C-verified-stars")
    return picked


def _clone(full, dest):
    """Clone with retries. Transient network failures are fixed by
    retrying; a definitive not-found/private/empty answer is a root
    cause, returned immediately instead of retried into fog."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    last = ""
    for attempt in range(3):
        if dest.exists():
            shutil.rmtree(dest)
        try:
            r = subprocess.run(
                ["git", "clone", "--depth", "1", "--quiet",
                 f"https://github.com/{full}.git", str(dest)],
                capture_output=True, text=True, timeout=180, env=env)
        except subprocess.TimeoutExpired:
            last = "clone timed out (180s)"
            continue
        if r.returncode == 0:
            return None, attempt
        last = (r.stderr or r.stdout).strip()
        if re.search(r"not found|authentication failed|could not read username",
                     last, re.I):
            return f"repo-unavailable: {last.splitlines()[-1][:160]}", attempt
        time.sleep(2 * (attempt + 1))
    return f"clone failed after 3 attempts: {last.splitlines()[-1][:160] if last else 'unknown'}", 2


def _check(blood_bin, check_dir, env):
    """blood check; on timeout, fix by extending once and re-measuring
    rather than downgrading to infra-error."""
    for budget in (180, 360):
        try:
            r = subprocess.run([blood_bin, "check"], cwd=check_dir, env=env,
                               capture_output=True, text=True, timeout=budget)
            out = (r.stdout + r.stderr).strip()
            return r.returncode, out, budget
        except subprocess.TimeoutExpired:
            continue
    return None, f"blood check timed out after extended retry (360s)", 360


def _run(blood_bin, args, cwd, env, budget):
    try:
        r = subprocess.run([blood_bin] + args, cwd=cwd, env=env,
                           capture_output=True, text=True, timeout=budget)
        return r.returncode, (r.stdout + r.stderr).strip()
    except subprocess.TimeoutExpired:
        return None, f"blood {' '.join(args)} timed out ({budget}s)"

def upgrade_trial(base, dest, check_dir, blood_bin, version, env, td):
    """Second verdict (samansalari, anomalyco/blood#4790): disposable
    checkout, refresh dependencies, record the lockfile diff, then
    blood check + blood test (+ blood build for binary entries).
    Never overwrites the as-shipped verdict."""
    rec = dict(base)
    rec.pop("error_category", None); rec.pop("suggested_fix", None)
    rec.pop("failure_stage", None); rec.pop("reached_source_check", None)
    rec.update(mode="upgrade-trial", executed_test_count=None,
               checked_at=datetime.datetime.now(datetime.timezone.utc)
               .strftime("%Y-%m-%dT%H:%M:%SZ"))
    lock = check_dir / "package.lock"
    before = lock.read_text(encoding="utf-8", errors="replace") if lock.exists() else ""
    code, out = _run(blood_bin, ["pkg", "update"], check_dir, env, 240)
    after = lock.read_text(encoding="utf-8", errors="replace") if lock.exists() else ""
    diff = list(difflib.unified_diff(before.splitlines(), after.splitlines(),
                                     "package.lock (as shipped)",
                                     "package.lock (regenerated)", lineterm=""))
    rec["lockfile_state"] = "regenerated" if lock.exists() else "none"
    rec["lockfile_diff_lines"] = len(diff)
    rec["lockfile_diff"] = "\n".join(diff)[:3000]
    if code is None or code != 0:
        lines = [l for l in out.splitlines() if l.strip()]
        rec.update(command="blood pkg update", verdict="error" if code is None else "fail",
                   detail=(lines[-1][:200] if lines else f"exit {code}"),
                   error_head="\n".join(lines[:6])[:600],
                   reached_source_check=False)
        return annotate(rec, version)
    manifest = check_dir / "package.blood"
    has_entry = manifest.exists() and bool(re.search(
        r"^\s*entry\s*:", manifest.read_text(encoding="utf-8", errors="replace"), re.M))
    rec["command"] = "blood check + blood test" + (" + blood build" if has_entry else "")
    code, out, _ = _check(blood_bin, check_dir, env)
    lines = [l for l in out.splitlines() if l.strip()]
    if code is None or code != 0:
        rec.update(verdict="error" if code is None else "fail",
                   detail=(lines[-1][:200] if lines else f"exit {code}"),
                   error_head="\n".join(lines[:6])[:600])
        return annotate(rec, version)
    rec["reached_source_check"] = True
    code, out = _run(blood_bin, ["test"], check_dir, env, 300)
    m = re.search(r"executed=(\d+)", out)
    rec["executed_test_count"] = int(m.group(1)) if m else None
    lines = [l for l in out.splitlines() if l.strip()]
    if code is None or code != 0:
        rec.update(verdict="error" if code is None else "fail",
                   detail="blood test: " + (lines[-1][:180] if lines else f"exit {code}"),
                   error_head="\n".join(lines[:6])[:600])
        if code:
            rec["error_category"] = "typecheck-failed"
        return annotate(rec, version)
    rec["build"] = "not-applicable"
    if has_entry:
        code, out = _run(blood_bin, ["build", "-o", str(Path(td) / "trial-bin")],
                         check_dir, env, 300)
        rec["build"] = "pass" if code == 0 else "fail"
        if code != 0:
            lines = [l for l in out.splitlines() if l.strip()]
            rec.update(verdict="error" if code is None else "fail",
                       detail="blood build: " + (lines[-1][:180] if lines else f"exit {code}"),
                       error_head="\n".join(lines[:6])[:600])
            if code:
                rec["error_category"] = "typecheck-failed"
            return annotate(rec, version)
    rec.update(verdict="pass", error_head="",
               detail=f"upgrade trial pass (check+test"
                      f"{'+build' if has_entry else ''}, "
                      f"executed={rec['executed_test_count']})")
    return annotate(rec, version)

def _vnum(v):
    return int(str(v).rsplit(".", 1)[1])

def ladder_versions(top, floor):
    return [f"0.0.{n}" for n in range(_vnum(top), _vnum(floor) - 1, -1)]

def blood_bins(top):
    """{version: binary path} from BLOOD_BINS / BLOOD_BIN_DIR / BLOOD_BIN."""
    bins = {}
    for pair in os.environ.get("BLOOD_BINS", "").split(","):
        if "=" in pair:
            v, path = pair.split("=", 1)
            bins[v.strip()] = path.strip()
    bindir = os.environ.get("BLOOD_BIN_DIR", "")
    if bindir:
        for d in Path(bindir).iterdir():
            if (d / "blood").exists():
                bins.setdefault(d.name, str(d / "blood"))
    if not bins:
        bins[top] = os.environ.get("BLOOD_BIN", "blood")
    return bins

def prior_verdicts(full, sha, mode="lock-updated"):
    """Existing own-probe as-shipped verdicts for this repo+head_sha,
    {blood_version: verdict}; reused so the ladder resumes across runs
    instead of re-measuring (cost cap) or overwriting observations."""
    cf = ROOT / "compat.yaml"
    if not cf.exists() or not sha:
        return {}
    doc = yaml.safe_load(cf.read_text(encoding="utf-8")) or {}
    return {r["blood_version"]: r["verdict"] for r in doc.get("results", [])
            if r.get("repo", "").lower() == full.lower()
            and r.get("head_sha") == sha
            and r.get("mode") == mode
            and r.get("command") == "blood check"
            and r.get("source") == OWN_SOURCE
            and r.get("verdict") in REAL}

def _check_candidates(base, dest, candidates, blood_bin, version, env,
                      update_lock=False):
    """blood check for one version on a disposable copy. With
    update_lock, `blood pkg update` first regenerates the lockfile
    with this version's binary (mode=lock-updated, the ladder's
    primary verdict); without it the published lockfile is untouched
    (mode=as-shipped, secondary record at the ladder top).
    Returns (record, check_dir)."""
    rec = dict(base, blood_version=version,
               mode="lock-updated" if update_lock else "as-shipped")
    for idx, cand in enumerate(candidates[:5]):
        check_dir = dest if cand == "." else dest / cand
        rec["subdir"] = cand if cand != "." else ""
        rec["lockfile_state"] = "original" if (check_dir / "package.lock").exists() else "none"
        upd_note, upd_err = "", ""
        if update_lock and (check_dir / "package.blood").exists():
            ucode, uout = _run(blood_bin, ["pkg", "update"], check_dir, env, 240)
            if ucode == 0:
                rec["lockfile_state"] = "updated"
                upd_note = "lock updated via blood pkg update; "
            else:
                # Root cause recorded, never downgraded; check still
                # runs so the verdict reflects the source state.
                rec["lockfile_state"] = "update-failed"
                ulines = [l for l in uout.splitlines() if l.strip()]
                upd_err = ("blood pkg update failed: "
                           + (ulines[-1][:160] if ulines else f"exit {ucode}"))
                upd_note = upd_err + "; "
                rec["pkg_update_error"] = "\n".join(ulines[:6])[:600]
        code, out, budget = _check(blood_bin, check_dir, env)
        if code is None:
            rec.update(verdict="error", detail=out)
            return annotate(rec, version), check_dir
        lines = [l for l in out.splitlines() if l.strip()]
        rec["detail"] = (upd_note + (lines[-1][:200] if lines else f"exit {code}"))[:260]
        rec["error_head"] = "\n".join(lines[:6])[:600] if code else ""
        if code and upd_err and not rec["error_head"]:
            rec["error_head"] = upd_err
        if code == 0:
            rec["verdict"] = "pass"
            rec["reached_source_check"] = True
            if idx:
                rec["detail"] = f"pass after subdir re-selection ({rec['subdir']})"
            return annotate(rec, version), check_dir
        cat, _ = classify_error(out + " " + upd_err, "fail")
        if cat in ("no-package-blood", "subdir-selection") \
                and idx + 1 < len(candidates[:5]):
            continue  # fix selection, re-measure
        rec["verdict"] = "fail"
        return annotate(rec, version), check_dir
    rec.update(verdict="error", detail="no candidate directory checked")
    return annotate(rec, version), dest

def probe(full, bins, top, tier="", declared_min="unknown"):
    """Version ladder for one repo. Returns one as-shipped record per
    newly measured version (+ upgrade-trial at the ladder top when the
    existing rule fires). Bracket: first pass going down = tested max,
    last pass before first fail below it = tested min."""
    floor = os.environ.get("BLOOD_LADDER_FLOOR", "0.0.21")
    if declared_min not in (None, "", "unknown") and _vnum(declared_min) > _vnum(floor):
        floor = declared_min
    versions = [v for v in ladder_versions(top, floor) if v in bins]
    if not versions:
        versions = [top]
    max_new = int(os.environ.get("BLOOD_LADDER_MAX_NEW", "6"))
    base = {"repo": full, "source": OWN_SOURCE,
            "probe_runner": "monikalnbo/awesome-blood probe.yml",
            "blood_version": top, "command": "blood check",
            "mode": "as-shipped", "lockfile_state": "none",
            "os_arch": f"{platform.system().lower()}-{platform.machine()}",
            "executed_test_count": None, "reached_source_check": False,
            "checked_at": datetime.datetime.now(datetime.timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ"),
            "run_url": os.environ.get("RUN_URL", ""),
            "ladder_top": top, "ladder_floor": floor}
    with tempfile.TemporaryDirectory(prefix="blood-probe-") as td:
        dest = Path(td) / "repo"
        err, attempts = _clone(full, dest)
        if attempts:
            base["clone_attempts"] = attempts + 1
        if err:
            base.update(verdict="error" if err.startswith("clone failed") else "fail",
                        head_sha="", detail=err)
            return [annotate(base, top)]
        rev = subprocess.run(["git", "-C", str(dest), "rev-parse", "HEAD"],
                             capture_output=True, text=True)
        sha = rev.stdout.strip() if rev.returncode == 0 else ""
        base["head_sha"] = sha
        if not sha:
            base.update(verdict="fail", detail="empty repository (no commits)")
            return [annotate(base, top)]
        manifests = sorted(dest.rglob("package.blood"),
                             key=lambda x: len(x.parts))
        base["has_package_blood"] = bool(manifests)
        if not any(dest.rglob("*.blood")):
            base.update(verdict="fail", subdir="",
                        detail="no .blood files in tree")
            return [annotate(base, top)]
        candidates = []
        if (dest / "package.blood").exists():
            candidates.append(".")
        for m in manifests:
            rel = str(m.parent.relative_to(dest))
            if rel not in candidates:
                candidates.append(rel)
        if not candidates:
            candidates = ["."]
        prior = prior_verdicts(full, sha)  # lock-updated ladder
        prior_shipped = prior_verdicts(full, sha, mode="as-shipped")
        records, measured = [], 0
        seen_pass = False
        for version in versions:
            verdict = prior.get(version)
            if verdict is None:
                if measured >= max_new:
                    break  # cap: bracket resumes next run via prior
                measured += 1
                env = dict(os.environ,
                           BLOOD_CACHE_DIR=str(Path(td) / f"cache-{version}"),
                           BLOOD_TOOLCHAIN="local")
                if version == top and top not in prior_shipped:
                    # Secondary record: published lockfile untouched.
                    work_s = Path(td) / "v-as-shipped"
                    shutil.copytree(dest, work_s, symlinks=True)
                    rec_s, _ = _check_candidates(
                        base, work_s, candidates, bins[version], version, env)
                    records.append(rec_s)
                work = Path(td) / f"v-{version}"
                shutil.copytree(dest, work, symlinks=True)
                rec, check_dir = _check_candidates(
                    base, work, candidates, bins[version], version, env,
                    update_lock=True)
                records.append(rec)
                verdict = rec["verdict"]
                # Upgrade trial only at the ladder top, existing rule.
                if version == top and (check_dir / "package.blood").exists() and (
                        tier.startswith("A") or not tier
                        or rec.get("failure_stage") == "dependency-resolution"):
                    records.append(upgrade_trial(
                        rec, work, check_dir, bins[version], version, env, td))
            if verdict == "pass":
                seen_pass = True
            elif verdict == "fail" and seen_pass:
                break  # fail below the lowest pass: both bounds bracketed
            # fail/error above any pass: keep descending to find the max
        return records


def merge_records(existing, new):
    """Observations retained per lestercrafton key: real pass/fail
    beats infra-error/skip/error regardless of age within one key;
    between two real verdicts the newer checked_at wins. A different
    scope (command/subdir/lockfile_state/...) is a different
    observation and never overwrites."""
    out = {observation_key(r): r for r in existing}
    for r in new:
        k = observation_key(r); old = out.get(k)
        if old is None:
            out[k] = r
        elif r.get("verdict") in REAL and old.get("verdict") not in REAL:
            out[k] = r
        elif r.get("verdict") in REAL and old.get("verdict") in REAL \
                and str(r.get("checked_at", "")) >= str(old.get("checked_at", "")):
            out[k] = r
        # else: infra/skip/error never overwrites a real older verdict
    return list(out.values())


def akash_records(src=AKASH_FEED):
    raw = Path(src).read_text(encoding="utf-8") if Path(src).exists() else \
        urllib.request.urlopen(urllib.request.Request(
            src, headers={"User-Agent": "awesome-blood-probe/1.0"}),
            timeout=60).read().decode("utf-8")
    feed = json.loads(raw)
    if feed.get("schema_version") != 1:
        raise SystemExit(f"Akash feed schema_version {feed.get('schema_version')!r} != 1; ingest deliberately")
    out = []
    for r in (feed.get("results") or {}).values():
        out.append({"repo": r["repo"], "source": AKASH_SOURCE,
                    "probe_runner": "AkashPriyadarshii/awesome-blood compat probe",
                    "blood_version": r.get("blood_version", ""),
                    "checked_at": r.get("checked_at", ""),
                    "run_url": r.get("run_url", ""),
                    "head_sha": r.get("head_sha", ""),
                    "subdir": r.get("subdir", ""),
                    "command": "blood check", "mode": "as-shipped",
                    "lockfile_state": "unknown", "os_arch": "unknown",
                    "executed_test_count": None,
                    "verdict": r.get("status", "error"),
                    "detail": (r.get("summary") or "")[:200],
                    "error_head": (r.get("error_head") or "")[:600]})
    print(f"akash feed: {len(out)} records, updated {feed.get('updated_at')}")
    return out


def tested_windows(records, top, declared=None):
    """Per-repo measured support window from own as-shipped blood-check
    observations at the latest head_sha: tested max = highest pass,
    tested min = lowest pass. Separate from index.yaml's declared
    window; an unmeasured/unpassed bound stays 'unknown'."""
    floor = os.environ.get("BLOOD_LADDER_FLOOR", "0.0.21")
    by_repo = {}
    for r in records:
        if r.get("source") != OWN_SOURCE or r.get("mode") != "lock-updated" \
                or r.get("command") != "blood check" or not r.get("head_sha"):
            continue
        by_repo.setdefault(r["repo"].lower(), []).append(r)
    windows = []
    for repo, rs in sorted(by_repo.items()):
        latest_sha = max(rs, key=lambda r: str(r.get("checked_at", "")))["head_sha"]
        rs = [r for r in rs if r["head_sha"] == latest_sha
              and r.get("verdict") in REAL]
        if not rs:
            continue
        passes = sorted((r["blood_version"] for r in rs
                         if r["verdict"] == "pass"), key=_vnum)
        fails = [r["blood_version"] for r in rs if r["verdict"] == "fail"]
        lo = passes[0] if passes else "unknown"
        hi = passes[-1] if passes else "unknown"
        closed_above = bool(passes) and (
            hi == top or any(_vnum(f) > _vnum(hi) for f in fails))
        closed_below = bool(passes) and (
            lo == floor or any(_vnum(f) < _vnum(lo) for f in fails))
        measured_vs = sorted({r["blood_version"] for r in rs}, key=_vnum)
        ladder_full = set(ladder_versions(top, floor)) <= set(measured_vs)
        # Window source (lnbo 2027-01-02): all-fail repos defer to
        # the repo's own declaration when one exists (declared =
        # author's claim, not our measurement; the all-fail
        # observation stays separate and never overwrites it).
        # No declaration + measured all-fail: window is unknown,
        # stated as unknown, never asserted as a version range.
        decl = (declared or {}).get(repo, {})
        dlo = decl.get("min_blood_version", "unknown")
        dhi = decl.get("max_blood_version", "unknown")
        has_decl = dlo != "unknown" or dhi != "unknown"
        if passes:
            wsource = "tested"
        elif has_decl:
            wsource = "declared"
        else:
            wsource = "unknown"
        windows.append({
            "repo": rs[0]["repo"], "head_sha": latest_sha,
            "window_source": wsource,
            "declared_min_blood_version": dlo,
            "declared_max_blood_version": dhi,
            "tested_min_blood_version": lo,
            "tested_max_blood_version": hi,
            "window_complete": closed_above and closed_below,
            # Full ladder measured, every version failed: the repo
            # passes on NO Blood version (lock updated). Partial
            # measurement only earns measured_all_fail.
            "all_versions_fail": bool(ladder_full and not passes),
            "measured_all_fail": bool(measured_vs and not passes),
            "measured_versions": measured_vs})
    return windows

def dump(records, out, version):
    for r in records:
        annotate(r, version)
        r.setdefault("source", OWN_SOURCE)
        r.setdefault("probe_runner", "monikalnbo/awesome-blood probe.yml")
    records = sorted(records, key=lambda r: r["repo"].lower())
    declared = {}
    try:
        idx = yaml.safe_load((ROOT / "index.yaml").read_text(encoding="utf-8"))
        for e in idx.get("packages", []):
            f = full_name(e)
            if f:
                declared[f.lower()] = {
                    "min_blood_version": e.get("min_blood_version", "unknown"),
                    "max_blood_version": e.get("max_blood_version", "unknown")}
    except Exception:
        declared = {}
    doc_windows = tested_windows(records, version, declared)
    doc = {"blood_version": version,
           "probe": "version ladder lock-updated blood check (pkg update per version, newest down, both support bounds; all_versions_fail = full ladder measured, none pass) + as-shipped secondary at ladder top + upgrade-trial at ladder top (pkg update, check, test, build)",
           "ladder": {"top": version,
                      "floor": os.environ.get("BLOOD_LADDER_FLOOR", "0.0.21"),
                      "max_new_per_repo_per_run":
                          int(os.environ.get("BLOOD_LADDER_MAX_NEW", "6"))},
           "tested_windows": doc_windows,
           "observation_key": ["repo", "head_sha", "blood_version", "command",
                               "subdir", "probe_runner", "lockfile_state"],
           "sources": [OWN_SOURCE, AKASH_SOURCE],
           "selection_cap": 1000, "total_probed": len(records),
           # Coverage is explicit: partial merges (some shards failed)
           # must never read as full coverage. Uncovered = indexed
           # repos with no record here; they are unmeasured, not pass.
           "coverage": {"measured_repos": len({r["repo"].lower() for r in records}),
                        "tested_window_repos": len(doc_windows)},
           "results": records}
    Path(out).write_text(
        "# Measured CI verdicts only. Declared versions live in index.yaml;\n"
        "# a repo absent here is unmeasured, never inferred.\n" +
        yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=100),
        encoding="utf-8")
    counts = {}
    for r in records:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    cats = {}
    for r in records:
        if r.get("error_category"):
            cats[r["error_category"]] = cats.get(r["error_category"], 0) + 1
    print(f"wrote {out}: {len(records)} probed, verdicts {counts}, "
          f"stale {sum(r.get('stale', False) for r in records)}, "
          f"error_categories {cats}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--select", action="store_true")
    ap.add_argument("--shard", help="i/n")
    ap.add_argument("--selection", help="selection JSON from --select (avoids re-selecting per shard)")
    ap.add_argument("--probe", nargs="+", metavar="OWNER/REPO")
    ap.add_argument("--merge", nargs="+", metavar="SHARD.yaml")
    ap.add_argument("--reclassify", action="store_true", help="re-annotate existing compat.yaml (root-cause fields, stale) and refresh Akash error text")
    ap.add_argument("--ingest-akash", nargs="?", const=AKASH_FEED, metavar="URL_OR_PATH")
    ap.add_argument("--limit", type=int, default=1000)
    ap.add_argument("--full", action="store_true", help="select every non-official, non-watchlist entry")
    ap.add_argument("--out", default="compat.yaml")
    a = ap.parse_args()
    version = os.environ.get("BLOOD_VERSION", "0.0.30")
    bins = blood_bins(version)
    index = yaml.safe_load((ROOT / "index.yaml").read_text(encoding="utf-8"))
    if a.reclassify:
        existing = ROOT / "compat.yaml"
        records = (yaml.safe_load(existing.read_text(encoding="utf-8")) or {}).get("results", [])
        # Refresh Akash records' error text so classification uses the
        # real error_head, keeping attribution; our records keep theirs.
        fresh = {r["repo"].lower(): r for r in akash_records()}
        for r in records:
            f = fresh.get(r["repo"].lower())
            if f and "Akash" in r.get("source", ""):
                r["error_head"] = f.get("error_head", "")
                if r.get("verdict") in ("infra-error", "skip"):
                    r["detail"] = f.get("detail", r.get("detail", ""))
        dump(records, a.out, version)
        return 0
    if a.merge or a.ingest_akash:
        records = []
        existing = ROOT / "compat.yaml"
        if existing.exists() and Path(a.out).resolve() == existing.resolve():
            records = (yaml.safe_load(existing.read_text(encoding="utf-8")) or {}).get("results", [])
        for f in a.merge or []:
            doc = yaml.safe_load(Path(f).read_text(encoding="utf-8")) or {}
            records = merge_records(records, doc.get("results", []))
        if a.ingest_akash:
            records = merge_records(records, akash_records(a.ingest_akash))
        dump(records, a.out, version)
        return 0
    if a.probe:
        declared = {}
        for e in index.get("packages", []):
            f = full_name(e)
            if f:
                declared[f.lower()] = e.get("min_blood_version", "unknown")
        dump([r for f in a.probe
              for r in probe(f, bins, version, "",
                             declared.get(f.lower(), "unknown"))],
             a.out, version)
        return 0
    if a.selection:
        picked = json.loads(Path(a.selection).read_text(encoding="utf-8"))
    else:
        picked = select(index, a.limit, full=a.full)
    if a.select:
        if a.out != "compat.yaml":
            Path(a.out).write_text(json.dumps(picked), encoding="utf-8")
        print(json.dumps(picked, indent=1))
        print(f"# selected {len(picked)}", file=sys.stderr)
        return 0
    if a.shard:
        i, n = (int(x) for x in a.shard.split("/"))
        mine = [p for k, p in enumerate(picked) if k % n == i]
        print(f"shard {i}/{n}: {len(mine)} repos", flush=True)
        records, probe_errors = [], 0
        for p in mine:
            # Per-repo isolation: one repo raising (e.g. dangling
            # symlinks breaking copytree, 2027-01-02 full sweep: 19/80
            # shards died this way) must not kill the whole shard.
            # The exception is recorded as verdict=error with
            # error_category=probe-exception (root cause in detail),
            # never downgraded to a pass/fail, and the shard still
            # exits non-zero at the end so the run stays red.
            try:
                got = probe(p["repo"], bins, version, p["tier"],
                            p.get("declared_min", "unknown"))
            except Exception as exc:  # noqa: BLE001 - recorded, re-raised via exit code
                probe_errors += 1
                got = [{"repo": p["repo"], "source": OWN_SOURCE,
                        "probe_runner": "monikalnbo/awesome-blood probe.yml",
                        "blood_version": version, "command": "blood check",
                        "mode": "lock-updated", "lockfile_state": "unknown",
                        "os_arch": f"{platform.system().lower()}-{platform.machine()}",
                        "executed_test_count": None,
                        "reached_source_check": False,
                        "checked_at": datetime.datetime.now(
                            datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "run_url": os.environ.get("RUN_URL", ""),
                        "head_sha": "", "has_package_blood": False,
                        "subdir": "", "verdict": "error",
                        "detail": f"probe-exception: {type(exc).__name__}: {exc}"[:260],
                        "error_head": f"probe-exception: {type(exc).__name__}: {exc}"[:600]}]
            for r in got:
                r["tier"] = p["tier"]
                records.append(r)
                print(f"  {r['verdict']:5} {p['repo']} [{r.get('mode')}]", flush=True)
            # Incremental dump: a later crash/timeout keeps every
            # repo measured so far (artifact upload is if: always()).
            dump(records, a.out, version)
        if probe_errors:
            print(f"shard {i}/{n}: {probe_errors} probe-exception repo(s); "
                  "results saved, exiting non-zero", file=sys.stderr)
            return 1
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
