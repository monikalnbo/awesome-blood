#!/usr/bin/env python3
"""Classify every index entry by declared Blood version.

Reads each repo's root package.blood / manifest.json (batched GraphQL,
50 repos per request) and extracts only explicit Blood-version
declarations (blood_version / blood_versions / min_blood / "blood": "0.0.x").
Entries with no explicit declaration get blood_versions: [unknown] --
never guessed from the package's own version, tags or commit dates.
Every repo is re-read on each run and newly declared versions are
merged in (follow each repo as it declares new Blood versions). Declared
compatibility is not CI verification, so entries also carry
tested_blood_version / compat_status from the daily `blood check`
results published at https://awesome-blood.pages.dev/data/compat.json
(AkashPriyadarshii/awesome-blood, credited; complementary project).
Usage: GITHUB_TOKEN=... python3 scripts/classify_versions.py [--dry-run]
Without GITHUB_TOKEN the local `gh` CLI login is used when available."""
import collections, json, os, re, subprocess, sys, urllib.request
from pathlib import Path
import yaml
ROOT = Path(__file__).resolve().parent.parent
GH_REPO = re.compile(r'^https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$')
VER = r'0\.0\.\d+'
PATTERNS = [
    re.compile(r'"?blood_versions?"?\s*[:=]\s*\[([^\]]*)\]'),
    re.compile(r'"(?:blood_version|min_blood|blood)"\s*:\s*"v?(' + VER + r')"'),
    re.compile(r'(?:blood_version|min_blood)\s*:\s*"?v?(' + VER + r')"'),
    re.compile(r'\bblood\s*:\s*"v?(' + VER + r')"'),
]

def token():
    t = os.environ.get('GITHUB_TOKEN', '')
    if not t:
        try:
            t = subprocess.run(['gh', 'auth', 'token'], capture_output=True,
                               text=True, timeout=15).stdout.strip()
        except Exception:
            t = ''
    return t

MIN_PATTERNS=[re.compile(r'"?(?:min_blood|min_toolchain|min_blood_version)"?\s*[:=]\s*"?v?('+VER+r')"')]
MAX_PATTERNS=[re.compile(r'"?(?:max_blood|max_toolchain|max_blood_version)"?\s*[:=]\s*"?v?('+VER+r')"')]
def extract_bounds(text):
    lo=[m.group(1) for pat in MIN_PATTERNS for m in pat.finditer(text or '')]
    hi=[m.group(1) for pat in MAX_PATTERNS for m in pat.finditer(text or '')]
    key=lambda v:int(v.rsplit('.',1)[1])
    return (min(lo,key=key) if lo else None, max(hi,key=key) if hi else None)

def extract(text):
    found = set()
    for pat in PATTERNS:
        for m in pat.finditer(text or ''):
            found.update(re.findall(VER, m.group(1)))
    return sorted(found, key=lambda v: int(v.rsplit('.', 1)[1]))

def fetch_blobs(repos, tok):
    """repos: [(key, owner, name)] -> {key: combined package.blood+manifest text}"""
    out = {}
    for i in range(0, len(repos), 50):
        batch = repos[i:i + 50]
        q = 'query{' + ' '.join(
            f'r{j}:repository(owner:"{o}",name:"{n}")'
            f'{{a:object(expression:"HEAD:package.blood"){{...on Blob{{text}}}}'
            f'b:object(expression:"HEAD:manifest.json"){{...on Blob{{text}}}}}}'
            for j, (_, o, n) in enumerate(batch)) + '}'
        req = urllib.request.Request(
            'https://api.github.com/graphql',
            data=json.dumps({'query': q}).encode(),
            headers={'User-Agent': 'awesome-blood-versions/1.0',
                     'Authorization': f'Bearer {tok}',
                     'Content-Type': 'application/json'})
        try:
            data = json.loads(urllib.request.urlopen(req, timeout=60).read())
        except Exception as e:
            print(f'batch {i // 50} failed: {e}')
            continue
        for j, (key, _, _) in enumerate(batch):
            node = (data.get('data') or {}).get(f'r{j}')
            if not node:
                continue
            out[key] = '\n'.join((node.get(k) or {}).get('text') or ''
                                 for k in ('a', 'b'))
        print(f'fetched {min(i + 50, len(repos))}/{len(repos)} repos')
    return out

def main():
    dry = '--dry-run' in sys.argv
    index = yaml.safe_load((ROOT / 'index.yaml').read_text(encoding='utf-8'))
    entries = index['packages']
    by_repo = collections.defaultdict(list)
    for e in entries:
        by_repo[e['repo'].lower()].append(e)
    repos = []
    for key, es in by_repo.items():
        m = GH_REPO.match(es[0]['repo'])
        if m and len(es) == 1:  # shared repos (official pkgs) stay unknown
            repos.append((key, m.group(1), m.group(2)))
    tok = token()
    blobs = fetch_blobs(repos, tok) if tok else {}
    if not tok:
        print('no token: marking undeclared entries unknown only')
    stats = collections.Counter()
    for e in entries:
        existing = [v for v in e.get('blood_versions') or [] if v != 'unknown']
        found = extract(blobs.get(e['repo'].lower(), ''))
        merged = sorted(set(existing) | set(found),
                        key=lambda v: int(v.rsplit('.', 1)[1]))
        e['blood_versions'] = merged or ['unknown']
        lo, hi = extract_bounds(blobs.get(e['repo'].lower(), ''))
        # Declared support window: explicit min/max declaration wins;
        # otherwise derive from the declared version list. A bound that
        # was never declared stays 'unknown' -- never guessed.
        e['min_blood_version'] = lo or (merged[0] if merged else 'unknown')
        e['max_blood_version'] = hi or (merged[-1] if merged else 'unknown')
        stats['declared' if merged else 'unknown'] += 1
        if set(found) - set(existing):
            stats['newly_declared'] += 1
            print(f" {e['name']}: {merged}")
    # CI-tested versions from AkashPriyadarshii's compat data (credited).
    tested = {}
    try:
        req = urllib.request.Request(
            'https://awesome-blood.pages.dev/data/compat.json',
            headers={'User-Agent': 'awesome-blood-versions/1.0'})
        compat = json.loads(urllib.request.urlopen(req, timeout=60).read())
        if compat.get('schema_version') != 1:
            raise ValueError(f"compat schema_version {compat.get('schema_version')} != 1; not ingesting")
        tested = {k.lower(): v for k, v in compat.get('results', {}).items()}
        indexed = {e['repo'].lower().removeprefix('https://github.com/') for e in entries}
        missing = sorted(set(tested) - indexed)
        if missing:
            print(f'compat entries not in index ({len(missing)}, not auto-added):', missing)
    except Exception as e:
        print('compat.json fetch failed:', e)
    n_tested = 0
    for e in entries:
        key = e['repo'].lower().removeprefix('https://github.com/')
        hit = tested.get(key)
        if hit and hit.get('blood_version'):
            e['tested_blood_version'] = hit['blood_version']
            e['compat_status'] = hit.get('status', 'unknown')
            n_tested += 1
        elif tested:
            e.pop('tested_blood_version', None)
            e.pop('compat_status', None)
    print(f'compat-tested entries: {n_tested}')
    counts = collections.Counter(
        v for e in entries for v in e['blood_versions'])
    tested_counts = collections.Counter(
        e['tested_blood_version'] for e in entries
        if e.get('tested_blood_version'))
    print('classification:', dict(stats), 'by version:', dict(counts),
          'tested:', dict(tested_counts))
    if dry:
        return
    index['version_classification'] = {
        'method': 'explicit blood_version/blood_versions/min_blood/max_blood declaration; min_blood_version/max_blood_version from explicit bounds or declared list, undeclared bound = unknown; '
                  'in root package.blood or manifest.json; otherwise unknown',
        'counts': dict(sorted(counts.items())),
        'tested_counts': dict(sorted(tested_counts.items())),
        'tested_source': 'https://awesome-blood.pages.dev/data/compat.json '
                         '(AkashPriyadarshii/awesome-blood daily blood check)',
    }
    (ROOT / 'index.yaml').write_text(
        '# Machine-readable index of the whole Blood ecosystem for agents and blood-pip.\n'
        + yaml.safe_dump(index, allow_unicode=True, sort_keys=False, width=100),
        encoding='utf-8')
    print('index.yaml updated')

if __name__ == '__main__':
    main()
