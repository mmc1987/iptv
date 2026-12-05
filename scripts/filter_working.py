#!/usr/bin/env python3
"""Probe M3U streams with ffprobe; write a playlist of entries that return video."""
import json
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

SRC = sys.argv[1]
OUT = sys.argv[2]
REPORT = sys.argv[3] if len(sys.argv) > 3 else None
PAR = int(sys.argv[4]) if len(sys.argv) > 4 else 12
TIMEOUT = int(sys.argv[5]) if len(sys.argv) > 5 else 20

lines = open(SRC, encoding='utf-8', errors='ignore').read().splitlines()
header = lines[0] if lines and lines[0].startswith('#EXTM3U') else '#EXTM3U'

entries = []
cur = None
for ln in lines[1:]:
    s = ln.strip()
    if s.startswith('#EXTINF:'):
        cur = {'tags': [], 'extinf': s, 'url': None}
        entries.append(cur)
    elif s.startswith('#'):
        if cur is not None and cur['url'] is None and s.startswith(('#EXTVLCOPT', '#KODIPROP')):
            cur['tags'].append(s)
    elif s and cur is not None and cur['url'] is None:
        cur['url'] = s
        cur = None
entries = [e for e in entries if e['url']]


def user_agent(tags):
    for t in tags:
        m = re.search(r'http-user-agent=(.*)', t)
        if m:
            ua = m.group(1).strip()
            while ua.startswith('#EXTVLCOPT:http-user-agent='):
                ua = ua[len('#EXTVLCOPT:http-user-agent='):]
            return ua
    return None


def probe(e):
    url = e['url']
    name = e['extinf'].split(',')[-1].strip()
    r = {'name': name, 'url': url, 'status': 'skip', 'codec': '', 'width': 0,
         'height': 0, 'secs': 0.0, 'err': ''}
    if not url.startswith(('http://', 'https://', 'rtmp://', 'rtsp://')):
        return r
    cmd = ['ffprobe', '-v', 'error', '-show_entries',
           'stream=codec_type,codec_name,width,height', '-of', 'json']
    ua = user_agent(e['tags'])
    if ua:
        cmd += ['-user_agent', ua]
    cmd += ['-i', url]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
        r['secs'] = round(time.time() - t0, 1)
        streams = json.loads(p.stdout or '{}').get('streams', [])
        video = [s for s in streams if s.get('codec_type') == 'video']
        if video:
            v = video[0]
            r.update(status='ok', codec=v.get('codec_name', ''),
                     width=v.get('width', 0), height=v.get('height', 0))
        elif streams:
            r['status'] = 'novideo'
        else:
            r['status'] = 'error'
            r['err'] = (p.stderr or '').strip()[:200]
    except subprocess.TimeoutExpired:
        r['secs'] = round(time.time() - t0, 1)
        r['status'] = 'timeout'
    except Exception as ex:
        r['secs'] = round(time.time() - t0, 1)
        r['status'] = 'error'
        r['err'] = str(ex)[:200]
    return r


results = []
with ThreadPoolExecutor(max_workers=PAR) as ex:
    for i, r in enumerate(ex.map(probe, entries), 1):
        results.append(r)
        if i % 50 == 0:
            print(f'  ...{i}/{len(entries)}', file=sys.stderr, flush=True)

by_url = {r['url']: r for r in results}
kept = [e for e in entries if by_url[e['url']]['status'] == 'ok']
with open(OUT, 'w', encoding='utf-8') as f:
    f.write(header + '\n')
    for e in kept:
        for t in e['tags']:
            f.write(t + '\n')
        f.write(e['extinf'] + '\n' + e['url'] + '\n')

if REPORT:
    with open(REPORT, 'w', encoding='utf-8') as f:
        json.dump(results, f, ensure_ascii=False, indent=1)

from collections import Counter
c = Counter(r['status'] for r in results)
print(f'total={len(results)} kept={len(kept)} ' +
      ' '.join(f'{k}={c[k]}' for k in ['ok', 'novideo', 'timeout', 'error', 'skip']))