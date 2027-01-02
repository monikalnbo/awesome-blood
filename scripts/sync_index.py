#!/usr/bin/env python3
"""Incremental whole-web sync: blood.supply registry + GitHub topics +
community awesome lists -> index.yaml + README category sections.
Every run also re-verifies the star count of every GitHub repo in the
index (batched GraphQL, 100 repos per request) and re-sorts each
category by stars, so counts never go stale between new-entry syncs.
Speed is the point: run daily (see .github/workflows/sync.yml, plus the
maintainer's 08:00/18:00 Asia/Shanghai syncs) so new Blood projects are
indexed within a day of appearing anywhere.
Usage: GITHUB_TOKEN=... python3 scripts/sync_index.py [--dry-run] [--no-stars] [--render]
--render re-renders index.yaml + both READMEs even when nothing changed
(e.g. after filling in description_zh translations or verified flags).
Without GITHUB_TOKEN the local `gh` CLI login is used when available."""
import json, os, re, sys, subprocess, urllib.request, urllib.parse, collections, datetime, concurrent.futures
from pathlib import Path
import yaml
# compat.yaml is tens of MB after the full ladder sweep; C loader keeps render/validate fast.
yaml.safe_load = lambda t: yaml.load(t, Loader=yaml.CSafeLoader)
ROOT=Path(__file__).resolve().parent.parent
UA={'User-Agent':'awesome-blood-sync/1.0'}
# Featured-spot contact shown in both READMEs. Enforced on every render so
# a hand edit or merge cannot silently revert it to the old QQ address.
CONTACT_EMAIL='lnbo@muse.ai'
OLD_CONTACT_EMAILS=('2725854295@qq.com',)
CATS=[('official-packages','Official packages','官方包'),('standard-library-extensions','Standard-library extensions','标准库扩展'),
('graphics-and-ui','Graphics and UI','图形与 UI'),('networking','Networking','网络'),
('agent-infrastructure','Agent infrastructure','Agent 基础设施'),('data-and-databases','Data and databases','数据与数据库'),
('tools-and-package-management','Tools and package management','工具与包管理'),('editor-support','Editor support','编辑器支持'),
('applications','Applications','应用'),('games','Games','游戏'),('learning-resources','Learning resources','学习资源'),
('community','Community lists and articles','社区清单与文章')]
LISTS=['neiii/awesome-blood','ExtraBinoss/awesome-blood','hashgraph-online/awesome-blood',
'ngmisl/awesome-blood','rbobillot/awesome-blood','Ucok23/awesome-blood','AkashPriyadarshii/awesome-blood']
_TOKEN=None
def github_token():
    global _TOKEN
    if _TOKEN is None:
        _TOKEN=os.environ.get('GITHUB_TOKEN','')
        if not _TOKEN:
            try: _TOKEN=subprocess.run(['gh','auth','token'],capture_output=True,text=True,timeout=15).stdout.strip()
            except Exception: _TOKEN=''
    return _TOKEN
def get(url,token=False):
    h=dict(UA)
    if token and github_token(): h['Authorization']=f"Bearer {github_token()}"
    return urllib.request.urlopen(urllib.request.Request(url,headers=h),timeout=60).read().decode('utf-8','ignore')
def clean_desc(desc):
    # Source lists sometimes bleed the next entry into a description
    # (literal "\n-  - ..." tails), which rendered as nameless README rows.
    d=re.split(r'\\n|\n', desc or '')[0]
    d=re.sub(r'<[^>]+>',' ',d)  # table-cell HTML bleed from source lists
    d=re.sub(r'\s*·\s*`[\d,]+ LOC`.*$','',re.sub(r'^\(\)\s*—\s*','',d))
    return re.sub(r'\s+',' ',d).strip(' -—:|').replace('|','/')[:220]
def classify(name,desc,official=False):
    t=(name+' '+(desc or '')).lower()
    if official: return 'official-packages'
    if 'awesome' in name.lower() or 'curated list' in t: return 'community'
    # End-user apps first: 'editor'/'tui'/'agent' in their blurb does not
    # make them editor support / UI libraries / agent infrastructure.
    if any(k in t for k in ['terminal emulator','menu bar monitor','cleanup utility','photo editor',
      'screenshot editor','markdown editor','notes app','spotify client','clipboard history','obs alternative']):
        return 'applications'
    for cat,keys in [('learning-resources',['learn blood','tutorial','by example','exercises']),
      ('editor-support',['syntax highlighting','jetbrains','neovim','highlight.js','emacs','zed','vscode','language server','tree-sitter']),
      ('games',['game','fps','minesweeper','puzzle','chess','arcade shooter','blackjack','fantasy console','wordle']),
      ('data-and-databases',['database','sqlite','postgres','mongo','redis','sql','orm','dataframe','clickhouse']),
      ('networking',['http','websocket','discord','mqtt','tcp','tls','grpc','web framework','wireguard','rpc']),
      ('tools-and-package-management',['package manager','installer','compiler','formatter','linter','benchmark','build system','build cache','test runner','code coverage','programming language','interpreter','runtime for',' ci ']),
      ('agent-infrastructure',['agent','mcp','llm','gpt','rag','tokenizer','embedding','hnsw','ai harness']),
      ('graphics-and-ui',['ui library','ui framework','terminal user interface','graphics','render','3d engine','gpu','canvas','native views','wayland compositor','icons','theme','font']),
      ('standard-library-extensions',['library','parser','uuid','hash','crypto','compression','regex','json','csv','algorithm','qr code','template engine','bindings between'])]:
        if any(k in t for k in keys): return cat
    return 'applications'

DENY=ROOT/'scripts'/'checked_non_blood.yaml'
REMOVED=ROOT/'scripts'/'removed_entries.yaml'
def removed_repos():
    """Repos verified as not Blood / gone and removed from the index.
    Community lists still carry them, so fetch_new must not re-add them.
    Each entry in removed_entries.yaml records repo + reason + date."""
    if not REMOVED.exists(): return set()
    return {str(e['repo']).lower() for e in (yaml.safe_load(REMOVED.read_text()) or [])}
def has_blood_code(full):
    """True if repo tree contains .blood files (topic:blood alone is ambiguous)."""
    try:
        meta=json.loads(get(f'https://api.github.com/repos/{full}',True))
        tree=json.loads(get(f"https://api.github.com/repos/{full}/git/trees/{meta['default_branch']}?recursive=1",True))
        return any(x['path'].endswith('.blood') for x in tree.get('tree',[]))
    except Exception:
        return False
def fetch_new(existing,existing_repos):
    found={}; removed=removed_repos()
    def add(name,repo,author,desc,source,verified,official=False,stars=None,install=None,shared=False):
        if repo.lower() in removed and not official: return
        key=(name.lower(),repo.lower())
        if key in existing or key in found: return
        # Registry sub-packages legitimately share one repo (e.g. the five
        # discord.* packages in infinitytmbots/discord.blood), like the
        # official packages share anomalyco/blood.
        if repo.lower() in existing_repos and not official and not shared: return
        if repo in ('https://github.com/anomalyco/blood','https://github.com/monikalnbo/awesome-blood') and not official: return
        # Org profile repos and GitHub pseudo-pages are not projects.
        if name=='.github' or re.match(r'https://github\.com/(topics|orgs|features|sponsors)/',repo): return
        e={'name':name,'repo':repo,'author':author,'category':classify(name,desc,official),
           'description':clean_desc(desc),
           # Chinese translation of description; empty until translated.
           # render() falls back to the English text and main() reports
           # every untranslated entry so it never silently stays English.
           'description_zh':'',
           'blood_versions':['unknown'],'min_blood_version':'unknown','max_blood_version':'unknown',
           'sources':[source]}
        if stars: e['stars']=stars
        if official: e['official']=True
        if author=='monikalnbo': e['maintainer']=True
        if install: e['install']=install
        if not verified: e['verified']=False
        found[key]=e
    try:
        reg=json.loads(get('https://blood.supply/api/registry'))
        for p in reg['packages']:
            add(p['name'],f"https://github.com/{p['owner']}/{p['repo']}",p['owner'],p['description'],
                'blood.supply/registry',True,p['official'],install=p['install'],shared=True)
    except Exception as e: print('registry fetch failed:',e)
    for topic in ['blood-lang','blood-language','bloodlang','blood-package']:
        for page in range(1,11):
            # sort=updated, not best-match: topic:blood-lang passed the
            # search API's 1000-result cap (1145 on 2026-12-28), and
            # best-match paging silently drops the newest 0-star repos.
            # Recently-updated first is what a daily sync must not miss;
            # older repos beyond the cap are already in the index.
            try: d=json.loads(get(f'https://api.github.com/search/repositories?q=topic:{topic}&per_page=100&page={page}&sort=updated&order=desc',True))
            except Exception as e: print('topic fetch failed:',topic,e); break
            for it in d.get('items',[]):
                add(it['name'],it['html_url'],it['owner']['login'],it.get('description'),
                    f'github-topic:{topic}',True,stars=it['stargazers_count'])
            if len(d.get('items',[]))<100: break

    # topic:blood is ambiguous (medical/games/...): only keep repos whose
    # tree actually contains .blood code. Checked non-Blood repos are cached
    # in scripts/checked_non_blood.yaml so daily runs stay fast.
    deny=set(yaml.safe_load(DENY.read_text()) or []) if DENY.exists() else set()
    cands=[]
    for page in range(1,11):
        try: d=json.loads(get(f'https://api.github.com/search/repositories?q=topic:blood&per_page=100&page={page}&sort=updated&order=desc',True))
        except Exception as e: print('topic fetch failed: blood',e); break
        for it in d.get('items',[]):
            full=it['full_name']
            if it['html_url'].lower() in existing_repos or full.lower() in deny: continue
            if full=='monikalnbo/awesome-blood': continue
            cands.append(it)
        if len(d.get('items',[]))<100: break
    if cands:
        with concurrent.futures.ThreadPoolExecutor(16) as ex:
            verdicts=list(ex.map(lambda it:has_blood_code(it['full_name']),cands))
        for it,ok in zip(cands,verdicts):
            if ok:
                add(it['name'],it['html_url'],it['owner']['login'],it.get('description'),
                    'github-topic:blood+code-verified',True,stars=it['stargazers_count'])
            else:
                deny.add(it['full_name'].lower())
        DENY.write_text(yaml.safe_dump(sorted(deny),allow_unicode=True),encoding='utf-8')
        print(f'topic:blood candidates checked {len(cands)}, verified {sum(verdicts)}')
    # Repos with package.blood but no topic at all: code search.
    seen=set()
    for page in range(1,11):
        q=urllib.parse.quote('filename:package.blood')
        try: d=json.loads(get(f'https://api.github.com/search/code?q={q}&per_page=100&page={page}&sort=indexed&order=desc',True))
        except Exception as e: print('code search failed:',e); break
        for it in d.get('items',[]):
            full=it['repository']['full_name']
            if full.lower() in seen: continue
            seen.add(full.lower())
            if f'https://github.com/{full}'.lower() in existing_repos: continue
            if full=='monikalnbo/awesome-blood': continue
            try: meta=json.loads(get(f'https://api.github.com/repos/{full}',True))
            except Exception: continue
            add(meta['name'],meta['html_url'],meta['owner']['login'],meta.get('description'),
                'github-code:package.blood',True,stars=meta['stargazers_count'])
        if len(d.get('items',[]))<100: break
    link=re.compile(r'\[([^\]]+)\]\((https://github\.com/([\w.-]+)/([\w.-]+?)(?:[/#)]|$)[^)]*)\)[^\n]*')
    for lst in LISTS:
        try: text=get(f'https://raw.githubusercontent.com/{lst}/HEAD/README.md')
        except Exception as e: print('list fetch failed:',lst,e); continue
        for m in link.finditer(text):
            owner,repo=m.group(3),m.group(4)
            if repo in ('issues','pulls'): continue
            desc=re.sub(r'\[.*?\]\(.*?\)','',m.group(0)).strip(' -—:|')
            add(repo,f'https://github.com/{owner}/{repo}',owner,desc,f'awesome-list:{lst}',False)
    return list(found.values())
GH_REPO=re.compile(r'^https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$')
def _graphql_stars(batch):
    """batch: [(key,owner,name)] -> {key:(stars,canonical_url)}; missing
    repos (deleted/renamed/private) come back absent, never raise per-repo."""
    q='query{'+' '.join(
        f'r{i}:repository(owner:"{owner}",name:"{name}"){{stargazerCount url}}'
        for i,(_,owner,name) in enumerate(batch))+'}'
    req=urllib.request.Request('https://api.github.com/graphql',
        data=json.dumps({'query':q}).encode(),
        headers={**UA,'Authorization':f"Bearer {github_token()}",
                 'Content-Type':'application/json'})
    data=json.loads(urllib.request.urlopen(req,timeout=60).read())
    out={}
    for i,(key,_,_) in enumerate(batch):
        node=(data.get('data') or {}).get(f'r{i}')
        if node: out[key]=(node['stargazerCount'],node['url'])
    return out
def refresh_stars(entries):
    """Re-verify stars for every unique GitHub repo in the index.
    Entries sharing one repo (the 112 official packages all live in
    anomalyco/blood) are queried once but not stamped with that repo's
    stars -- it would credit every package with the language's count.
    Returns stats; entries are mutated in place."""
    by_repo=collections.defaultdict(list)
    for e in entries: by_repo[e['repo'].lower()].append(e)
    repos=[]
    for key,es in by_repo.items():
        m=GH_REPO.match(es[0]['repo'])
        if m: repos.append((key,m.group(1),m.group(2)))
    stats={'repos_checked':0,'repos_missing':[],'entries_changed':0,'shared_repos':0}
    if not repos: return stats
    if not github_token():
        print('star refresh skipped: no GITHUB_TOKEN and no gh login'); return stats
    found={}
    import time
    for i in range(0,len(repos),100):
        batch=repos[i:i+100]
        # Rapid-fire GraphQL batches hit secondary rate limits (403 on
        # batches 33-35, 2026-12-28): pace them and retry with backoff
        # instead of silently leaving 300 repos' stars stale.
        for attempt,delay in enumerate([0,5,20,60]):
            if delay: time.sleep(delay)
            try: found.update(_graphql_stars(batch)); break
            except Exception as e:
                print(f'star batch {i//100} attempt {attempt+1} failed: {e}')
        time.sleep(0.5)
    # GraphQL misses renames; REST follows the redirect to the new name.
    missing=[r for r in repos if r[0] not in found]
    def rest_star(r):
        try:
            meta=json.loads(get(f'https://api.github.com/repos/{r[1]}/{r[2]}',True))
            return r[0],(meta['stargazers_count'],meta['html_url'])
        except Exception: return r[0],None
    if missing:
        with concurrent.futures.ThreadPoolExecutor(16) as ex:
            for key,val in ex.map(rest_star,missing):
                if val: found[key]=val
                else: stats['repos_missing'].append(key)
    stats['repos_checked']=len(found)
    for key,owner,name in repos:
        if key not in found: continue
        stars,canonical=found[key]; es=by_repo[key]
        if canonical.lower()!=key:  # renamed/transferred: follow it
            new_owner=canonical.rstrip('/').rsplit('/',2)[-2]
            for e in es:
                e['repo']=canonical
                if not e.get('official'): e['author']=new_owner
            stats['entries_changed']+=1
            print(f" repo moved: {key} -> {canonical}")
        if len(es)>1:
            stats['shared_repos']+=1
            # Stamp the repo's stars only on its primary entry (discovered
            # as a repo, not only as a registry sub-package); sub-packages
            # and the 112 official packages get none.
            base=key.rstrip('/').rsplit('/',1)[-1]
            primary=[e for e in es if e['name'].lower()==base or
                     any(s!='blood.supply/registry' for s in (e.get('sources') or []))]
            if len(primary)==1 and primary[0].get('stars')!=stars:
                primary[0]['stars']=stars; stats['entries_changed']+=1
            continue
        e=es[0]
        if e.get('stars')!=stars: e['stars']=stars; stats['entries_changed']+=1
    print(f"stars refreshed: {stats['repos_checked']}/{len(repos)} repos verified, "
          f"{stats['entries_changed']} entries changed, "
          f"{len(stats['repos_missing'])} unreachable, "
          f"{stats['shared_repos']} shared-repo groups not stamped")
    for key in stats['repos_missing'][:10]: print(' unreachable:',key)
    return stats
def dedupe_moved(entries):
    """A renamed repo can collide with a fresh entry for its new name
    (old entry follows the redirect onto the same URL). Merge those,
    keeping the entry named after the repo; official packages sharing
    anomalyco/blood are intentional and untouched."""
    by_repo=collections.defaultdict(list)
    for e in entries: by_repo[e['repo'].lower()].append(e)
    drop=set()
    for repo,es in by_repo.items():
        if len(es)<2 or all(e.get('official') for e in es): continue
        # Distinct registry packages sharing one repo are not duplicates:
        # blood.supply lists e.g. discord.gateway/.model/.rest/.redis/.store
        # as separate packages inside infinitytmbots/discord.blood.
        reg=[e for e in es if 'blood.supply/registry' in (e.get('sources') or [])]
        if len(reg)>1 and len({e['name'].lower() for e in reg})==len(reg): continue
        base=repo.rstrip('/').rsplit('/',1)[-1]
        es.sort(key=lambda e:(e['name'].lower()!=base,e.get('verified') is False,
                              -len(e.get('description') or '')))
        keep=es[0]
        for e in es[1:]:
            keep['sources']=sorted(set(keep.get('sources',[]))|set(e.get('sources',[])))
            if e.get('stars') is not None: keep['stars']=e['stars']
            drop.add(id(e)); print(f" deduped {e['name']} into {keep['name']} ({repo})")
    return [e for e in entries if id(e) not in drop]
def compat_verdicts():
    f=ROOT/'compat.yaml'
    if not f.exists(): return {}
    doc=yaml.safe_load(f.read_text(encoding='utf-8')) or {}
    # Display the latest applicable observation: as-shipped blood
    # check first (upgrade-trial is a second verdict in compat.yaml,
    # never the headline), current version before stale, real
    # verdicts before infra, newest checked_at last tiebreak.
    best={}
    for r in doc.get('results',[]):
        k=r['repo'].lower()
        rank=(r.get('mode')=='lock-updated', r.get('mode')=='as-shipped', r.get('command')=='blood check',
              not r.get('stale'), r.get('verdict') in ('pass','fail'),
              str(r.get('checked_at','')))
        if k not in best or rank>best[k][0]: best[k]=(rank,r)
    return {k:v[1] for k,v in best.items()}
def compat_windows():
    f=ROOT/'compat.yaml'
    if not f.exists(): return {}
    doc=yaml.safe_load(f.read_text(encoding='utf-8')) or {}
    return {w['repo'].lower():w for w in doc.get('tested_windows',[])}
def render(entries,lang,watchlist=()):
    compat=compat_verdicts(); windows=compat_windows()
    counts=collections.Counter(e['category'] for e in entries); out=[]
    for slug,en,zh in CATS:
        out.append(f"\n## {en if lang=='en' else zh} ({counts[slug]})\n")
        for e in entries:
            if e['category']!=slug: continue
            star=f" ★{e['stars']}" if e.get('stars') else ''
            if lang=='zh':
                mark=' *(维护者的包)*' if e.get('maintainer') else ''
                unv=' *(未经证实)*' if e.get('verified') is False else ''
            else:
                mark=" *(maintainer's package)*" if e.get('maintainer') else ''
                unv=' *(unverified)*' if e.get('verified') is False else ''
            declared=[v for v in e.get('blood_versions') or [] if v!='unknown']
            bv=f" — Blood {' / '.join(declared)}" if declared else ''
            lo,hi=e.get('min_blood_version'),e.get('max_blood_version')
            if lo and hi and lo!='unknown' and hi!='unknown' and lo!=hi:
                bv+=f" ({'支持' if lang=='zh' else 'supports'} {lo}–{hi})"
            if e.get('tested_blood_version'):
                tested='已测 Blood' if lang=='zh' else 'tested Blood'
                bv+=f" — {tested} {e['tested_blood_version']} ({e.get('compat_status','unknown')})"
            m=GH_REPO.match(e['repo'])
            if m:
                w=windows.get(f"{m.group(1)}/{m.group(2)}".lower())
                if w:
                    tlo,thi=w.get('tested_min_blood_version'),w.get('tested_max_blood_version')
                    if tlo and thi and 'unknown' not in (tlo,thi) and tlo!=thi:
                        bv+=f" — {'实测支持' if lang=='zh' else 'tested'} {tlo}–{thi}"
                    if w.get('all_versions_fail'):
                        if w.get('window_source')=='declared':
                            dlo,dhi=w.get('declared_min_blood_version'),w.get('declared_max_blood_version')
                            bv+=f" — ⚠️ {'作者声明支持' if lang=='zh' else 'author declares support'} {dlo}–{dhi}，{'实测全版本未通过' if lang=='zh' else 'measured: no version passes'}"
                        else:
                            bv+=f" — ⚠️ {'无声明，实测全版本未通过，支持窗口未知' if lang=='zh' else 'no declaration; measured: no version passes; support window unknown'}"
                c=compat.get(f"{m.group(1)}/{m.group(2)}".lower())
                if c:
                    bv+=f" — {'CI 实测' if lang=='zh' else 'CI-verified'} Blood {c['blood_version']}: {c['verdict']}"
                    if c.get('stale'): bv+=f" ({'旧版本判定' if lang=='zh' else 'stale'})"
                    if c.get('subdir'): bv+=f" ({'子目录' if lang=='zh' else 'subdir'}: {c['subdir']})"
                    if c.get('error_category'): bv+=f" [{c['error_category']}]"
            text=(e.get('description_zh') or e.get('description')) if lang=='zh' else e.get('description')
            desc=f" — {text}" if text else ''
            out.append(f"- [{e['name']}]({e['repo']}){star} by @{e['author']}{desc}{mark}{unv}{bv}")
    if watchlist:
        title='空仓 / 待观望' if lang=='zh' else 'Watchlist (empty / awaiting evidence)'
        note=('以下仓库暂无 .blood / package.blood 实证，不计入正式总数；'
              '一旦推送 Blood 代码，下一次同步核实后自动转入正式分类。'
              if lang=='zh' else
              'No .blood / package.blood evidence yet; not counted in the '
              'official total. Once Blood code is pushed, the next sync '
              'verifies and promotes them into the main categories.')
        out.append(f"\n## {title} ({len(watchlist)})\n\n{note}\n")
        for e in watchlist:
            star=f" ★{e['stars']}" if e.get('stars') else ''
            text=(e.get('description_zh') or e.get('description')) if lang=='zh' else e.get('description')
            desc=f" — {text}" if text else ''
            out.append(f"- [{e['name']}]({e['repo']}){star} by @{e['author']}{desc} "
                       f"*({e.get('watchlist_reason','unverified')})*")
    return '\n'.join(out)
def anchor(heading):
    # GitHub heading anchor: lowercase, drop punctuation, spaces -> hyphens.
    return re.sub(r'\s+','-',re.sub(r'[^\w\s-]','',heading.lower(),flags=re.UNICODE)).strip('-')
def render_toc(entries,lang,watchlist=()):
    counts=collections.Counter(e['category'] for e in entries)
    lines=['<!-- TOC:START (generated by scripts/sync_index.py, do not edit by hand) -->']
    for slug,en,zh in CATS:
        name=en if lang=='en' else zh
        lines.append(f"- [{name} ({counts[slug]})](#{anchor(f'{name} ({counts[slug]})')})")
    if watchlist:
        name='空仓 / 待观望' if lang=='zh' else 'Watchlist (empty / awaiting evidence)'
        lines.append(f"- [{name} ({len(watchlist)})](#{anchor(f'{name} ({len(watchlist)})')})")
    lines.append('<!-- TOC:END -->')
    return '\n'.join(lines)
def main():
    dry='--dry-run' in sys.argv
    index=yaml.safe_load((ROOT/'index.yaml').read_text(encoding='utf-8'))
    watchlist=index.get('watchlist',[])
    existing={(e['name'].lower(),e['repo'].lower()) for e in index['packages']}
    if '--render-only' in sys.argv:
        new=[]; print('render-only: skipping fetch and star refresh')
    else:
        # Watchlist repos are known but unproven: never re-add them as new
        # formal entries; promote only on fresh .blood evidence.
        known={e['repo'].lower() for e in index['packages']+watchlist}
        new=fetch_new(existing,known)
        promoted=[]
        for e in list(watchlist):
            m=GH_REPO.match(e['repo'])
            if m and has_blood_code(f"{m.group(1)}/{m.group(2)}"):
                e.pop('watchlist_reason',None); e.pop('verified',None)
                promoted.append(e); watchlist.remove(e)
                print(' watchlist promoted (Blood code found):',e['repo'])
        new+=promoted
        print(f"{len(new)} new entries")
        for e in new[:20]: print(' +',e['repo'])
    entries=index['packages']+new
    stats={'entries_changed':0}
    if '--no-stars' not in sys.argv and '--render-only' not in sys.argv: stats=refresh_stars(entries)
    entries=dedupe_moved(entries)
    # A repo can enter under an old name from a community list and only
    # reveal itself as a removed non-Blood repo when refresh_stars follows
    # the rename (lassejlv/bloodcast -> vestergaardtechnology/bloodcast,
    # 2026-12-28). Drop anything landing on the removed list.
    removed=removed_repos()
    kept=[e for e in entries if e.get('official') or e['repo'].lower() not in removed]
    if len(kept)!=len(entries):
        for e in entries:
            if e not in kept: print(' dropped removed repo:',e['repo'])
        stats['entries_changed']=stats.get('entries_changed',0)+(len(entries)-len(kept))
        entries=kept
    if dry: return
    untranslated=[e for e in entries if e.get('description') and not e.get('description_zh')]
    if untranslated:
        print(f"WARNING: {len(untranslated)} entries have no Chinese description yet "
              f"(description_zh empty; zh README falls back to English):")
        for e in untranslated[:20]: print('  untranslated:',e['repo'])
    if not new and not stats['entries_changed'] and '--render' not in sys.argv and '--render-only' not in sys.argv:
        print('no new entries and no star changes; index unchanged'); return
    for e in entries: e['description']=clean_desc(e.get('description'))
    order={c[0]:i for i,c in enumerate(CATS)}
    entries.sort(key=lambda x:(order[x['category']],-(x.get('stars') or 0),x['name'].lower()))
    index['packages']=entries; index['total_entries']=len(entries)
    index['watchlist']=watchlist; index['watchlist_total']=len(watchlist)
    # Maintainer's day boundary (08:00/18:00 syncs), not the runner's UTC.
    from zoneinfo import ZoneInfo
    index['updated']=datetime.datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    if stats.get('repos_checked'): index['stars_refreshed']=index['updated']
    (ROOT/'index.yaml').write_text('# Machine-readable index of the whole Blood ecosystem for agents and blood-pip.\n'+yaml.safe_dump(index,allow_unicode=True,sort_keys=False,width=100),encoding='utf-8')
    for fname,lang,start,end in [('README.md','en','## Official packages','## Early launch incentive'),
                                  ('README.zh-CN.md','zh','## 官方包','## 前期启动激励')]:
        text=(ROOT/fname).read_text(encoding='utf-8')
        for old in OLD_CONTACT_EMAILS: text=text.replace(old,CONTACT_EMAIL)
        text=re.sub(r'\*\*\d+ (entries|条)\*\*',f"**{len(entries)} {'entries' if lang=='en' else '条'}**",text)
        text=re.sub(r'(\(updated |（更新于 )\d{4}-\d{2}-\d{2}',rf"\g<1>{index['updated']}",text)
        # Badges + version counts are derived from the records, never hand-edited.
        text=re.sub(r'(badge/entries-)\d+(-)',rf"\g<1>{len(entries)}\g<2>",text)
        unknown=sum(1 for e in entries if (e.get('blood_versions') or ['unknown'])==['unknown'])
        text=re.sub(r'(\*\*unknown )\d+(\*\*)',rf"\g<1>{unknown}\g<2>",text)
        text=re.sub(r'(\*\*unknown )\d+( 条\*\*)',rf"\g<1>{unknown}\g<2>",text)
        tested=sum(1 for e in entries if e.get('tested_blood_version'))
        text=re.sub(r'\d+( indexed entries have tested data)',rf"{tested}\g<1>",text)
        text=re.sub(r'\d+( 条已收录条目有实测数据)',rf"{tested}\g<1>",text)
        by_ver=collections.Counter(e['tested_blood_version'] for e in entries if e.get('tested_blood_version'))
        if by_ver:
            en=', '.join(f"{by_ver[v]} on Blood {v}" for v in sorted(by_ver))
            zh='，'.join(f"{by_ver[v]} 条在 Blood {v}" for v in sorted(by_ver))
            text=re.sub(r'\d+ on Blood 0\.0\.\d+(?:, \d+ on Blood 0\.0\.\d+)*',en,text)
            text=re.sub(r'\d+ 条在 Blood 0\.0\.\d+(?:，\d+ 条在 Blood 0\.0\.\d+)*',zh,text)
        if '<!-- TOC:START' in text:
            text=re.sub(r'<!-- TOC:START.*?<!-- TOC:END -->',render_toc(entries,lang,watchlist),text,flags=re.S)
        i=text.index(start); j=text.index(end)
        text=text[:i]+render(entries,lang,watchlist).strip()+'\n\n'+text[j:]
        (ROOT/fname).write_text(text,encoding='utf-8')
    print(f"index now {len(entries)} entries")
if __name__=='__main__': main()
