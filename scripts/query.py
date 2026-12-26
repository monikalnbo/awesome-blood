#!/usr/bin/env python3
"""Fast local query over index.yaml: python3 scripts/query.py discord
   python3 scripts/query.py --category networking --author monikalnbo
   python3 scripts/query.py --blood-version 0.0.23   (declared or CI-tested)
   python3 scripts/query.py --blood-version unknown"""
import argparse, sys, time
from pathlib import Path
import yaml
def main():
    ap=argparse.ArgumentParser(); ap.add_argument('keyword',nargs='?',default='')
    ap.add_argument('--category'); ap.add_argument('--author'); ap.add_argument('--limit',type=int,default=50)
    ap.add_argument('--blood-version')
    a=ap.parse_args(); t0=time.perf_counter()
    idx=yaml.load((Path(__file__).parent.parent/'index.yaml').read_text(encoding='utf-8'),Loader=getattr(yaml,'CSafeLoader',yaml.SafeLoader))
    kw=a.keyword.lower(); hits=[]
    for e in idx['packages']:
        if a.category and e['category']!=a.category: continue
        if a.author and e['author'].lower()!=a.author.lower(): continue
        if a.blood_version and a.blood_version not in (e.get('blood_versions') or []) \
           and a.blood_version!=e.get('tested_blood_version'): continue
        if kw and kw not in (e['name']+' '+e.get('description','')+' '+e['author']).lower(): continue
        hits.append(e)
    for e in hits[:a.limit]:
        print(f"{e['name']}  [{e['category']}]  @{e['author']}  {e['repo']}")
        if e.get('description'): print(f"  {e['description']}")
    print(f"-- {len(hits)} hits / {idx['total_entries']} entries in {(time.perf_counter()-t0)*1000:.0f} ms",file=sys.stderr)
if __name__=='__main__': main()
