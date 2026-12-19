#!/usr/bin/env python3
"""Time a full progressive import through the helper the way the viewer drives it (docs/perf-helper.md).
usage: bench_helper.py MODEL.zip [--serve src/serve.py] [--work DIR] [--jobs N] [--opens 2] [--label L] [--json out.json] [-- extra serve.py args]

Starts serve.py (any checkout's), then for each open: uploads the file (resumable chunks over 16 MB, as the viewer does),
answers the selection with "all", fetches every part GLB as soon as part_done names it (4 at a time, as the viewer does),
and records when each stage ended. Opens after the first reuse the same work dir and helper process, so they show what
a second look at the same model costs. Prints one line per open and, with --json, writes every number.
Only counts, sizes and times are recorded: never a file or part name."""
import argparse, json, os, socket, subprocess, sys, tempfile, threading, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
HERE = os.path.dirname(os.path.abspath(__file__))


def free_port():
    s = socket.socket(); s.bind(('127.0.0.1', 0)); p = s.getsockname()[1]; s.close(); return p


def req(base, path, data=None, headers=None, method=None, timeout=600):
    r = urllib.request.Request(base + path, data=data, headers=headers or {}, method=method or ('POST' if data is not None else 'GET'))
    return urllib.request.urlopen(r, timeout=timeout)


def upload(base, path, try_cached=True):
    """the viewer's order: ask whether the helper already has this file (new helpers), else upload it"""
    name = os.path.basename(path); size = os.path.getsize(path)
    if try_cached:
        try:
            sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'src'))
            from asmcache import zip_identity
            ident = zip_identity(path)
            if ident:
                r = req(base, '/jobs', data=json.dumps(dict(cached=ident, filename=name)).encode(), headers={'Content-Type': 'application/json'})
                return json.load(r)['job'], 'cached'
        except urllib.error.HTTPError as e:
            if e.code not in (404, 400, 403): raise
        except ImportError: pass
    if size <= 16 << 20:
        with open(path, 'rb') as f: return json.load(req(base, '/jobs', data=f.read(), headers={'X-Filename': name}))['job'], 'post'
    m = json.load(req(base, '/uploads', data=b'', headers={'X-Filename': name, 'X-Size': str(size)})); uid = m['upload']; chunk = 8 << 20; off = 0
    with open(path, 'rb') as f:
        while off < size:
            b = f.read(chunk)
            off = json.load(req(base, f'/uploads/{uid}', data=b, headers={'X-Offset': str(off), 'Content-Type': 'application/octet-stream'}, method='PUT'))['offset']
    return json.load(req(base, f'/uploads/{uid}/complete', data=b''))['job'], 'chunks'


def one_open(base, path):
    t0 = time.time(); T = {}; mark = lambda k: T.setdefault(k, round(time.time() - t0, 2))
    job, how = upload(base, path); mark('upload')
    fetched = dict(n=0, bytes=0); lk = threading.Lock(); pool = ThreadPoolExecutor(4); futs = []; counts = dict(part_done=0, part_failed=0, part_retry=0, instances=0, parts=0)

    def fetch(url):
        b = req(base, url).read()
        with lk: fetched['n'] += 1; fetched['bytes'] += len(b)
    ev = None
    for raw in req(base, f'/jobs/{job}/events', timeout=36000):
        l = raw.decode().rstrip()
        if l.startswith('event:'): ev = l[7:]; continue
        if not l.startswith('data:'): continue
        d = json.loads(l[6:])
        if ev == 'plan':
            mark('plan'); counts['instances'] = sum(1 for i in d['instances'] if i.get('part')); counts['parts'] = len(d['parts'])
            req(base, f'/jobs/{job}/select', data=json.dumps({'all': True}).encode(), headers={'Content-Type': 'application/json'}).read()
        elif ev == 'part_done':
            counts['part_done'] += 1; mark('first_part'); futs.append(pool.submit(fetch, d['url']))
        elif ev in ('part_failed', 'part_retry'): counts[ev] += 1
        elif ev in ('mates', 'mates_unavailable'): mark('mates')
        elif ev == 'drawings': mark('drawings')
        elif ev == 'job_done':
            mark('job_done'); T['helper_seconds'] = d.get('seconds'); T['ok'] = d.get('ok'); break
    for f in futs: f.result()
    pool.shutdown(); mark('all_parts_fetched')
    return dict(how=how, times=T, counts=counts, glb_files=fetched['n'], glb_mb=round(fetched['bytes'] / 1048576, 1))


def main():
    ap = argparse.ArgumentParser(); ap.add_argument('model'); ap.add_argument('--serve', default=os.path.join(os.path.dirname(HERE), 'src', 'serve.py'))
    ap.add_argument('--work'); ap.add_argument('--jobs', type=int); ap.add_argument('--opens', type=int, default=2); ap.add_argument('--label', default='')
    ap.add_argument('--json'); ap.add_argument('--restart', action='store_true', help='restart the helper between opens (the cache must survive a restart)')
    a, extra = ap.parse_known_args(); extra = [x for x in extra if x != '--']
    work = a.work or tempfile.mkdtemp(prefix='bench-work-'); port = free_port(); base = f'http://127.0.0.1:{port}'
    cmd = [sys.executable, a.serve, '--port', str(port), '--work', work, '--select-timeout', '600'] + (['--jobs', str(a.jobs)] if a.jobs else []) + extra

    def boot():
        t = time.time(); p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(600):
            try: req(base, '/health', timeout=1).read(); return p, round(time.time() - t, 2)
            except Exception: time.sleep(0.1)
        p.kill(); raise SystemExit('helper did not start')
    p, boot_s = boot(); out = dict(label=a.label, model_mb=round(os.path.getsize(a.model) / 1048576, 1), jobs=a.jobs, helper_boot_s=boot_s, opens=[])
    try:
        for k in range(a.opens):
            if k and a.restart: p.kill(); p.wait(); p, _ = boot()
            r = one_open(base, a.model); out['opens'].append(r); t = r['times']
            print(f"{a.label} open {k + 1} ({r['how']}): upload {t.get('upload')}s  plan {t.get('plan')}s  first part {t.get('first_part')}s  helper done {t.get('job_done')}s  all GLBs fetched {t.get('all_parts_fetched')}s  "
                  f"parts {r['counts']['part_done']} ok / {r['counts']['part_failed']} failed / {r['counts']['part_retry']} retried, {r['glb_files']} GLBs {r['glb_mb']} MB", flush=True)
    finally: p.kill()
    if a.json: json.dump(out, open(a.json, 'w'), indent=1)


if __name__ == '__main__': main()
