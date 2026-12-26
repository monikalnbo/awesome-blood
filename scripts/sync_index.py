#!/usr/bin/env python3
"""Incremental whole-web sync: blood.supply registry + GitHub topics +
community awesome lists -> index.yaml + README category sections.
Every run also re-verifies the star count of every GitHub repo in the
index (batched GraphQL, 100 repos per request) and re-sorts each
category by stars, so counts never go stale between new-entry syncs.
Speed is the point: run daily (see .github/workflows/sync.yml, plus the
maintainer's 08:00/18:00 Asia/Shanghai syncs) so new Blood projects are
indexed within a day of appearing anywhere.
Usage: GITHUB_TOKEN=... python3 scripts/sync_index.py [--dry-run] [--no-stars]
Without GITHUB_TOKEN the local `gh` CLI login is used when available."""
import json, os, re, sys, subprocess, urllib.request, urllib.parse, collections, datetime, concurrent.futures
from pathlib import Path
import yaml
ROOT=Path(__file__).resolve().parent.parent
UA={'User-Agent':'awesome-blood-sync/1.0'}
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
def has_blood_code(full):
    """True if repo tree contains .blood files (topic:blood alone is ambiguous)."""
    try:
        meta=json.loads(get(f'https://api.github.com/repos/{full}',True))
        tree=json.loads(get(f"https://api.github.com/repos/{full}/git/trees/{meta['default_branch']}?recursive=1",True))
        return any(x['path'].endswith('.blood') for x in tree.get('tree',[]))
    except Exception:
        return False
def fetch_new(existing,existing_repos):
    found={}
    def add(name,repo,author,desc,source,verified,official=False,stars=None,install=None):
        key=(name.lower(),repo.lower())
        if key in existing or key in found: return
        if repo.lower() in existing_repos and not official: return
        if repo in ('https://github.com/anomalyco/blood','https://github.com/monikalnbo/awesome-blood') and not official: return
        # Org profile repos and GitHub pseudo-pages are not projects.
        if name=='.github' or re.match(r'https://github\.com/(topics|orgs|features|sponsors)/',repo): return
        e={'name':name,'repo':repo,'author':author,'category':classify(name,desc,official),
           'description':clean_desc(desc),
           'blood_versions':['unknown'],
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
                'blood.supply/registry',True,p['official'],install=p['install'])
    except Exception as e: print('registry fetch failed:',e)
    for topic in ['blood-lang','blood-language','bloodlang','blood-package']:
        for page in range(1,11):
            try: d=json.loads(get(f'https://api.github.com/search/repositories?q=topic:{topic}&per_page=100&page={page}',True))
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
    for i in range(0,len(repos),100):
        batch=repos[i:i+100]
        try: found.update(_graphql_stars(batch))
        except Exception as e: print(f'star batch {i//100} failed: {e}')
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
        if len(es)>1:
            stats['shared_repos']+=1; continue
        e=es[0]
        if e.get('stars')!=stars: e['stars']=stars; stats['entries_changed']+=1
        if canonical.lower()!=key:  # renamed/transferred: follow it
            e['repo']=canonical; stats['entries_changed']+=1
            print(f" repo moved: {key} -> {canonical}")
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
        base=repo.rstrip('/').rsplit('/',1)[-1]
        es.sort(key=lambda e:(e['name'].lower()!=base,e.get('verified') is False,
                              -len(e.get('description') or '')))
        keep=es[0]
        for e in es[1:]:
            keep['sources']=sorted(set(keep.get('sources',[]))|set(e.get('sources',[])))
            if e.get('stars') is not None: keep['stars']=e['stars']
            drop.add(id(e)); print(f" deduped {e['name']} into {keep['name']} ({repo})")
    return [e for e in entries if id(e) not in drop]
def render(entries,lang):
    counts=collections.Counter(e['category'] for e in entries); out=[]
    for slug,en,zh in CATS:
        out.append(f"\n## {en if lang=='en' else zh} ({counts[slug]})\n")
        for e in entries:
            if e['category']!=slug: continue
            star=f" ★{e['stars']}" if e.get('stars') else ''
            mark=" *(maintainer's package)*" if e.get('maintainer') else ''
            unv=' *(unverified)*' if e.get('verified') is False else ''
            declared=[v for v in e.get('blood_versions') or [] if v!='unknown']
            bv=f" — Blood {' / '.join(declared)}" if declared else ''
            if e.get('tested_blood_version'):
                bv+=f" — tested Blood {e['tested_blood_version']} ({e.get('compat_status','unknown')})"
            desc=f" — {e['description']}" if e.get('description') else ''
            out.append(f"- [{e['name']}]({e['repo']}){star} by @{e['author']}{desc}{mark}{unv}{bv}")
    return '\n'.join(out)
def main():
    dry='--dry-run' in sys.argv
    index=yaml.safe_load((ROOT/'index.yaml').read_text(encoding='utf-8'))
    existing={(e['name'].lower(),e['repo'].lower()) for e in index['packages']}
    new=fetch_new(existing,{e['repo'].lower() for e in index['packages']})
    print(f"{len(new)} new entries")
    for e in new[:20]: print(' +',e['repo'])
    entries=index['packages']+new
    stats={'entries_changed':0}
    if '--no-stars' not in sys.argv: stats=refresh_stars(entries)
    entries=dedupe_moved(entries)
    if dry: return
    if not new and not stats['entries_changed']:
        print('no new entries and no star changes; index unchanged'); return
    for e in entries: e['description']=clean_desc(e.get('description'))
    order={c[0]:i for i,c in enumerate(CATS)}
    entries.sort(key=lambda x:(order[x['category']],-(x.get('stars') or 0),x['name'].lower()))
    index['packages']=entries; index['total_entries']=len(entries)
    # Maintainer's day boundary (08:00/18:00 syncs), not the runner's UTC.
    from zoneinfo import ZoneInfo
    index['updated']=datetime.datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
    if stats.get('repos_checked'): index['stars_refreshed']=index['updated']
    (ROOT/'index.yaml').write_text('# Machine-readable index of the whole Blood ecosystem for agents and blood-pip.\n'+yaml.safe_dump(index,allow_unicode=True,sort_keys=False,width=100),encoding='utf-8')
    for fname,lang,start,end in [('README.md','en','## Official packages','## Early launch incentive'),
                                  ('README.zh-CN.md','zh','## 官方包','## 前期启动激励')]:
        text=(ROOT/fname).read_text(encoding='utf-8')
        text=re.sub(r'\*\*\d+ (entries|条)\*\*',f"**{len(entries)} {'entries' if lang=='en' else '条'}**",text)
        text=re.sub(r'(\(updated |（更新于 )\d{4}-\d{2}-\d{2}',rf"\g<1>{index['updated']}",text)
        i=text.index(start); j=text.index(end)
        text=text[:i]+render(entries,lang).strip()+'\n\n'+text[j:]
        (ROOT/fname).write_text(text,encoding='utf-8')
    print(f"index now {len(entries)} entries")
if __name__=='__main__': main()
