#!/usr/bin/env python3
"""Whole-assembly cache and persistent workers (docs/perf-helper.md).
A second open of the same file starts without an upload ({"cached": identity}), sends what a cold import sends
(plan, part GLBs and triangle counts, features, drawings, properties, mates: compared with a --no-cache --one-shot-workers
helper), converts only the parts the first open left out, survives a helper restart, and a changed file is a miss.
Uses ipb_viz's tools/examples/sample-arm-with-drawings.zip (a checkout next to this one), else SLD_ARM_ZIP.
usage: python3 tests/test_asm_cache.py"""
import hashlib, json, os, shutil, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request, zipfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, os.path.join(ROOT, 'src'))
ZIP = os.environ.get('SLD_ARM_ZIP') or os.path.join(os.path.dirname(ROOT), 'ipb_viz', 'tools', 'examples', 'sample-arm-with-drawings.zip')
from asmcache import zip_identity, file_identity
fails = 0
def check(name, ok, detail=''):
    global fails
    print(('PASS  ' if ok else 'FAIL  ') + name + ('' if ok else '  ' + str(detail)[:400]), flush=True); fails += 0 if ok else 1
def free_port():
    s = socket.socket(); s.bind(('127.0.0.1', 0)); p = s.getsockname()[1]; s.close(); return p
def call(base, path, data=None, headers=None):
    try:
        with urllib.request.urlopen(urllib.request.Request(base + path, data=data, headers=headers or {}), timeout=60) as r: return r.status, r.read()
    except urllib.error.HTTPError as e: return e.code, e.read()
class Helper:
    def __init__(h, work, *extra):
        h.port = free_port(); h.base = f'http://127.0.0.1:{h.port}'
        h.p = subprocess.Popen([sys.executable, os.path.join(ROOT, 'src', 'serve.py'), '--port', str(h.port), '--work', work, '--jobs', '2', '--select-timeout', '600', *extra], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(300):
            try: h.health = json.loads(urllib.request.urlopen(h.base + '/health', timeout=1).read()); return
            except Exception: time.sleep(0.1)
        raise SystemExit('helper did not start')
    def stop(h): h.p.kill(); h.p.wait()
    def open(h, path, select=None, cached=True):
        """select: None = all, else a function(plan) -> instance ids"""
        how = 'upload'
        if cached:
            st, b = call(h.base, '/jobs', json.dumps(dict(cached=file_identity(path), filename=os.path.basename(path))).encode(), {'Content-Type': 'application/json'})
            if st == 200: job = json.loads(b)['job']; how = 'cached'
        if how == 'upload':
            st, b = call(h.base, '/jobs', open(path, 'rb').read(), {'X-Filename': os.path.basename(path)}); job = json.loads(b)['job']
        out = []; ev = None
        for raw in urllib.request.urlopen(f'{h.base}/jobs/{job}/events', timeout=600):
            l = raw.decode().rstrip()
            if l.startswith('event:'): ev = l[7:]
            elif l.startswith('data:'):
                d = json.loads(l[6:]); out.append((ev, d))
                if ev == 'plan': call(h.base, f'/jobs/{job}/select', json.dumps({'all': True} if select is None else {'instance_ids': select(d)}).encode(), {'Content-Type': 'application/json'})
                if ev == 'job_done': break
        glbs = {d['key']: hashlib.sha1(call(h.base, d['url'])[1]).hexdigest() for e, d in out if e == 'part_done'}
        return how, out, glbs
def first(ev, kind): return next((d for e, d in ev if e == kind), None)
def summary(ev, glbs):
    plan = first(ev, 'plan'); m = first(ev, 'mates')
    return dict(instances=[{k: i.get(k) for k in ('id', 'path', 'part', 'matrix', 'hidden', 'suppressed', 'level', 'nha')} for i in plan['instances']], parts=sorted(json.dumps(p, sort_keys=True) for p in plan['parts']), docs=plan['docs'],
                tris={d['key']: (d['tris'], d['failed_faces']) for e, d in ev if e == 'part_done'}, features={d['key']: d['features'] for e, d in ev if e == 'part_features'},
                drawings=first(ev, 'drawings'), properties=[d for e, d in ev if e == 'properties'], mates=m and (len(m['joints']), len(m['mates'])), glbs=glbs,
                failed=sorted(d['key'] for e, d in ev if e == 'part_failed'))
def main():
    if not os.path.exists(ZIP): print('SKIP  no sample zip at ' + ZIP); return
    tmp = tempfile.mkdtemp(); z = os.path.join(tmp, 'arm.zip'); shutil.copy(ZIP, z)
    try:
        # the reference: a helper as it was (no assembly cache, a new process per part)
        ref = Helper(os.path.join(tmp, 'ref'), '--no-cache', '--one-shot-workers')
        check('a --no-cache --one-shot-workers helper says so in /health', ref.health.get('cache') is False and ref.health.get('workers') == 'one-shot', ref.health)
        _, rev, rglb = ref.open(z); ref.stop(); R = summary(rev, rglb)
        check('reference import converts parts', len(R['tris']) >= 3, R['tris'])
        both = {d['key'] for e, d in rev if e == 'part_done'} & {d['key'] for e, d in rev if e == 'part_failed'}
        check('no part is reported both done and failed', not both, sorted(both))
        H = Helper(os.path.join(tmp, 'w'))
        check('/health: assembly cache on, persistent workers', H.health.get('cache') is True and H.health.get('workers') == 'persistent', H.health)
        # first open: only the instances of two parts
        def two(plan):
            keep = sorted({i['part'] for i in plan['instances'] if i.get('part')})[:2]
            return [i['id'] for i in plan['instances'] if i.get('part') in keep]
        how1, ev1, g1 = H.open(z, select=two)
        check('first open uploads (the helper has never seen the file)', how1 == 'upload', how1)
        done1 = {d['key'] for e, d in ev1 if e == 'part_done'}
        check('first open converts only the selected parts', 1 <= len(done1) <= 2 and not any(d.get('cached') for e, d in ev1 if e == 'part_done'), done1)
        check('persistent workers make the same GLBs as one-shot processes', all(g1[k] == R['glbs'][k] for k in done1), {k: (g1[k], R['glbs'].get(k)) for k in done1})
        # second open, everything: no upload, the first open's parts from the cache, the rest converted
        how2, ev2, g2 = H.open(z)
        jd2 = first(ev2, 'job_done'); cached2 = {d['key'] for e, d in ev2 if e == 'part_done' and d.get('cached')}
        check('second open starts from the cache: no upload', how2 == 'cached', how2)
        check('second open: earlier parts come from the cache, only the rest is converted', cached2 == done1 and jd2.get('converted') == len(R['tris']) + len(R['failed']) - len(done1), (sorted(cached2), sorted(done1), jd2))
        # third open: all from the cache, and the same as the reference in every respect
        how3, ev3, g3 = H.open(z); jd3 = first(ev3, 'job_done'); S = summary(ev3, g3)
        check('third open: nothing converted', how3 == 'cached' and jd3.get('converted') == 0 and jd3.get('ok') == (not R['failed']), jd3)
        for k in ('instances', 'parts', 'docs', 'tris', 'features', 'drawings', 'properties', 'mates', 'glbs', 'failed'):
            check(f'cached open matches a cold import: {k}', S[k] == R[k], (S[k], R[k]))
        st, b = call(H.base, f"/jobs/{json.loads(json.dumps([d for e, d in ev3 if e == 'part_done'][0]))['url'].split('/')[2]}/docs/0.pdf")
        check('a drawing PDF is served from the cache entry', st == 200 and b[:4] == b'%PDF', st)
        H.stop()
        # the cache survives a restart
        H2 = Helper(os.path.join(tmp, 'w')); how4, ev4, _ = H2.open(z)
        check('after a helper restart the file is still cached', how4 == 'cached' and first(ev4, 'job_done').get('converted') == 0, (how4, first(ev4, 'job_done')))
        # a changed file is a miss
        z2 = os.path.join(tmp, 'arm2.zip'); shutil.copy(z, z2)
        with zipfile.ZipFile(z2, 'a') as zf: zf.writestr('note.txt', 'changed')
        check('a changed ZIP has another identity', zip_identity(z2) != zip_identity(z) and zip_identity(z2).startswith('z1-'), (zip_identity(z2), zip_identity(z)))
        st, _ = call(H2.base, '/jobs', json.dumps(dict(cached=zip_identity(z2), filename='arm2.zip')).encode(), {'Content-Type': 'application/json'})
        check('the helper does not claim a file it has not seen', st == 404, st)
        st, _ = call(H2.base, '/jobs', json.dumps(dict(cached='../etc', filename='x.zip')).encode(), {'Content-Type': 'application/json'})
        check('a malformed identity is refused', st == 404, st)
        how5, ev5, _ = H2.open(z2); check('the changed file is uploaded and converted (from the part cache)', how5 == 'upload' and first(ev5, 'job_done').get('ok'), (how5, first(ev5, 'job_done')))
        H2.stop()
        # size limit: a tiny limit keeps only the newest entry
        H3 = Helper(os.path.join(tmp, 'w'), '--asm-cache-gb', '0.0000001'); H3.open(z); H3.stop()
        ents = [e for e in os.listdir(os.path.join(tmp, 'w', 'asm')) if e[:3] in ('z1-', 'f1-')]
        check('the cache keeps to its size limit (least recently used go first)', ents == [zip_identity(z)], ents)
    finally: shutil.rmtree(tmp, ignore_errors=True)
    print('OK' if not fails else f'{fails} FAILED'); sys.exit(1 if fails else 0)
if __name__ == '__main__': main()
