#!/usr/bin/env python3
"""Probe M3U streams with ffprobe plus a throughput check.

HLS: download the first segments, require download rate >= 1.5x media bitrate.
Direct live streams: pull 8s of media with ffmpeg and time it; the network
must sustain realtime pacing (8s of media within ~10.7s wall time).
"""
import json
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor


def parse(text):
    lines = text.splitlines()
    header = lines[0] if lines and lines[0].startswith('#EXTM3U') else '#EXTM3U'
    entries, cur = [], None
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
    return header, [e for e in entries if e['url']]


def user_agent(tags):
    for t in tags:
        m = re.search(r'http-user-agent=(.*)', t)
        if m:
            ua = m.group(1).strip()
            while ua.startswith('#EXTVLCOPT:http-user-agent='):
                ua = ua[len('#EXTVLCOPT:http-user-agent='):]
            return ua
    return None


def resolve(base, ref):
    if ref.startswith('http'):
        return ref
    if ref.startswith('/'):
        return re.match(r'(https?://[^/]+)', base).group(1) + ref
    return base.split('?')[0].rsplit('/', 1)[0] + '/' + ref


def curl_text(url, timeout, ua):
    cmd = ['curl', '-sgL', '--max-time', str(timeout)]
    if ua:
        cmd += ['-A', ua]
    p = subprocess.run(cmd + [url], capture_output=True, text=True, timeout=timeout + 5)
    if not p.stdout.strip() and not ua:
        p = subprocess.run(cmd + ['-A', 'Lavf/61.7.100', url],
                           capture_output=True, text=True, timeout=timeout + 5)
    return p.stdout


def curl_bytes(url, timeout, ua):
    cmd = ['curl', '-sgL', '--max-time', str(timeout), '-o', '/dev/null',
           '-w', '%{size_download} %{time_total}']
    if ua:
        cmd += ['-A', ua]
    p = subprocess.run(cmd + [url], capture_output=True, text=True, timeout=timeout + 5)
    size, t = p.stdout.split()
    if int(size) == 0 and not ua:
        p = subprocess.run(cmd + ['-A', 'Lavf/61.7.100', url],
                           capture_output=True, text=True, timeout=timeout + 5)
        size, t = p.stdout.split()
    return int(size), float(t)


def ffmpeg_media(url, ua):
    cmd = ['ffmpeg', '-v', 'error', '-progress', 'pipe:2', '-nostats']
    if ua:
        cmd += ['-user_agent', ua]
    cmd += ['-i', url, '-t', '8', '-map', '0', '-c', 'copy', '-f', 'mpegts', 'pipe:1']
    t0 = time.time()
    p = subprocess.run(cmd, capture_output=True, timeout=25)
    el = time.time() - t0
    dur = 0.0
    for line in p.stderr.decode(errors='ignore').splitlines():
        if line.startswith('out_time_us='):
            try:
                dur = int(line.split('=')[1]) / 1e6
            except ValueError:
                pass
        elif line.startswith('out_time='):
            t = line.split('=')[1].strip()
            try:
                h, m, s = t.split(':')
                dur = int(h) * 3600 + int(m) * 60 + float(s)
            except ValueError:
                pass
    return len(p.stdout), el, dur


def probe(e, timeout=20):
    url = e['url']
    name = e['extinf'].split(',')[-1].strip()
    r = {'name': name, 'url': url, 'status': 'skip', 'codec': '', 'width': 0,
         'height': 0, 'bitrate': 0, 'dl_kbps': 0, 'media_kbps': 0, 'headroom': 0,
         'secs': 0.0, 'err': ''}
    if not url.startswith(('http://', 'https://', 'rtmp://', 'rtsp://')):
        return r
    ua = user_agent(e['tags'])
    cmd = ['ffprobe', '-v', 'error', '-show_entries',
           'stream=codec_type,codec_name,width,height:format=bit_rate', '-of', 'json']
    if ua:
        cmd += ['-user_agent', ua]
    cmd += ['-i', url]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        r['secs'] = round(time.time() - t0, 1)
        data = json.loads(p.stdout or '{}')
        streams = data.get('streams', [])
        video = [s for s in streams if s.get('codec_type') == 'video']
        if video:
            v = video[0]
            r.update(status='ok', codec=v.get('codec_name', ''),
                     width=v.get('width', 0), height=v.get('height', 0))
            r['bitrate'] = int(data.get('format', {}).get('bit_rate') or 0)
            if r['codec'] not in ('h264', 'mpeg2video', 'mpeg4', 'vc1', 'wmv3'):
                r['status'] = 'codec'
                r['err'] = 'unsupported codec: ' + r['codec']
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


def speed(e, r):
    url, ua = e['url'], user_agent(e['tags'])
    try:
        if '.m3u8' in url.split('?')[0]:
            body = curl_text(url, 8, ua)
            if '#EXT-X-STREAM-INF' in body:
                var = [l.strip() for l in body.splitlines() if l.strip() and not l.startswith('#')]
                if not var:
                    return
                url = resolve(url, var[0])
                body = curl_text(url, 8, ua)
            segs, pend = [], None
            for l in body.splitlines():
                l = l.strip()
                if l.startswith('#EXTINF:'):
                    pend = float(l.split(':')[1].split(',')[0])
                elif l and not l.startswith('#') and pend is not None:
                    segs.append((resolve(url, l), pend))
                    pend = None
            if not segs:
                return
            got, t, md = 0, 0.0, 0.0
            for su, sd in segs[:3]:
                b, tt = curl_bytes(su, 10, ua)
                got += b
                t += tt
                md += sd
            if t <= 0 or md <= 0 or got == 0:
                return
            rate, media = got / t, got / md
            r['dl_kbps'] = round(rate * 8 / 1000)
            r['media_kbps'] = round(media * 8 / 1000)
            r['headroom'] = round(rate / media, 2)
            r['status'] = 'ok' if rate >= 1.5 * media else 'slow'
        else:
            b, el, dur = ffmpeg_media(url, ua)
            if b == 0 or el <= 0:
                return
            if dur < 6:
                r['status'] = 'slow'
                r['err'] = f'stream ended early: {dur:.1f}s of media'
                return
            pacing = dur / el
            r['dl_kbps'] = round(b * 8 / el / 1000)
            r['media_kbps'] = round(b * 8 / dur / 1000)
            r['headroom'] = round(pacing, 2)
            r['status'] = 'ok' if pacing >= 0.75 else 'slow'
    except Exception:
        pass


def write_playlist(path, header, entries, results):
    by_url = {r['url']: r for r in results}
    kept = [e for e in entries if by_url.get(e['url'], {}).get('status') == 'ok']
    with open(path, 'w', encoding='utf-8') as f:
        f.write(header + '\n')
        for e in kept:
            for t in e['tags']:
                f.write(t + '\n')
            f.write(e['extinf'] + '\n' + e['url'] + '\n')
    return len(kept)


def main():
    out = sys.argv[1]
    report = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] != '-' else None
    par = int(sys.argv[3]) if len(sys.argv) > 3 else 12
    timeout = int(sys.argv[4]) if len(sys.argv) > 4 else 20
    srcs = sys.argv[5:]

    from collections import Counter
    all_results = []
    seen_urls = set()
    kept = 0
    with open(out, 'w', encoding='utf-8') as f:
        for si, src in enumerate(srcs):
            header, entries = parse(open(src, encoding='utf-8', errors='ignore').read())
            if si == 0:
                f.write(header + '\n')
            results = []
            with ThreadPoolExecutor(max_workers=par) as ex:
                for i, r in enumerate(ex.map(lambda e: probe(e, timeout), entries), 1):
                    results.append(r)
                    if i % 50 == 0:
                        print(f'  probe[{si}] ...{i}/{len(entries)}', file=sys.stderr, flush=True)
            ok_idx = [i for i, r in enumerate(results) if r['status'] == 'ok']
            with ThreadPoolExecutor(max_workers=max(4, par // 2)) as ex:
                for i, _ in enumerate(ex.map(lambda i: speed(entries[i], results[i]), ok_idx), 1):
                    if i % 25 == 0:
                        print(f'  speed[{si}] ...{i}/{len(ok_idx)}', file=sys.stderr, flush=True)
            for e, r in zip(entries, results):
                r['src'] = si
                if r['status'] == 'ok' and e['url'] not in seen_urls:
                    seen_urls.add(e['url'])
                    for t in e['tags']:
                        f.write(t + '\n')
                    f.write(e['extinf'] + '\n' + e['url'] + '\n')
                    kept += 1
            all_results.extend(results)
            c = Counter(r['status'] for r in results)
            print(f'src[{si}] {src}: total={len(results)} ' +
                  ' '.join(f'{k}={c[k]}' for k in ['ok', 'slow', 'codec', 'novideo', 'timeout', 'error', 'skip']),
                  flush=True)
    if report:
        with open(report, 'w', encoding='utf-8') as f:
            json.dump(all_results, f, ensure_ascii=False, indent=1)
    print(f'kept={kept}')


if __name__ == '__main__':
    main()