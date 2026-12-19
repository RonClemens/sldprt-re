#!/usr/bin/env python3
"""Progressive detail of a part while it converts (src/preview.py): part_preview 'points' (its edges as dots), then 'faces' (the faces meshed so
far), then part_done (the solid); each preview is a GLB in the part's own coordinates, inside the finished part's box. --no-preview sends none.
SLD_PREVIEW_AFTER=0 makes every part of the small sample arm preview (a real import previews only parts still converting after 1 s).
Uses ipb_viz's tools/examples/sample-arm-with-drawings.zip (a checkout next to this one), else SLD_ARM_ZIP.  usage: python3 tests/test_preview.py"""
import json, os, socket, struct, subprocess, sys, tempfile, time, urllib.request
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ZIP = os.environ.get('SLD_ARM_ZIP') or os.path.join(os.path.dirname(ROOT), 'ipb_viz', 'tools', 'examples', 'sample-arm-with-drawings.zip')
fails = 0
def check(name, ok, detail=''):
    global fails
    print(('PASS  ' if ok else 'FAIL  ') + name + ('' if ok else '  ' + str(detail)[:400]), flush=True); fails += 0 if ok else 1
def glb(b):
    """(json, bin) of a GLB"""
    n = struct.unpack_from('<I', b, 12)[0]; js = json.loads(b[20:20 + n]); return js, b[28 + n:]
def positions(b):
    js, bin_ = glb(b); a = js['accessors'][js['meshes'][0]['primitives'][0]['attributes']['POSITION']]; v = js['bufferViews'][a['bufferView']]
    import numpy as np
    return js['meshes'][0]['primitives'][0].get('mode', 4), np.frombuffer(bin_, '<f4', a['count'] * 3, v.get('byteOffset', 0)).reshape(-1, 3)
def run(extra, env):
    s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close(); base = f'http://127.0.0.1:{port}'
    p = subprocess.Popen([sys.executable, os.path.join(ROOT, 'src', 'serve.py'), '--port', str(port), '--work', tempfile.mkdtemp(), '--jobs', '2', '--select-timeout', '0', '--no-cache', *extra],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=dict(os.environ, **env))
    try:
        for _ in range(300):
            try: urllib.request.urlopen(base + '/health', timeout=1); break
            except Exception: time.sleep(0.1)
        job = json.load(urllib.request.urlopen(urllib.request.Request(base + '/jobs', data=open(ZIP, 'rb').read(), headers={'X-Filename': 'arm.zip'})))['job']
        ev = []; e = None
        for raw in urllib.request.urlopen(f'{base}/jobs/{job}/events', timeout=600):
            l = raw.decode().rstrip()
            if l.startswith('event:'): e = l[7:]
            elif l.startswith('data:'):
                ev.append((e, json.loads(l[6:])))
                if e == 'job_done': break
        files = {d['url']: urllib.request.urlopen(base + d['url']).read() for k, d in ev if k in ('part_preview', 'part_done')}
        return ev, files
    finally: p.kill()
def main():
    if not os.path.exists(ZIP): print('SKIP  no sample zip at ' + ZIP); return
    import numpy as np
    ev, files = run([], dict(SLD_PREVIEW_AFTER='0', SLD_PREVIEW_EVERY='0'))
    done = {d['key']: d for k, d in ev if k == 'part_done'}
    check('the sample converts', len(done) >= 3, sorted(done))
    for key in sorted(done):
        seq = [(k, d) for k, d in ev if d.get('key') == key and k in ('part_preview', 'part_done')]
        stages = [d.get('stage', 'solid') if k == 'part_preview' else 'solid' for k, d in seq]
        ok_order = stages and stages[0] == 'points' and stages[-1] == 'solid' and all(x == 'faces' for x in stages[1:-1]) and 'faces' in stages
        check(f'{key}: points, then faces, then the solid', ok_order, stages)
        mode, F = positions(files[done[key]['url']]); lo, hi = F.min(0), F.max(0); mg = 1e-4 + 0.02 * (hi - lo).max()
        pts = [d for k, d in seq if k == 'part_preview' and d['stage'] == 'points']
        if pts:
            m, P = positions(files[pts[0]['url']])
            check(f'{key}: the points preview is a POINTS GLB inside the finished part\'s box', m == 0 and len(P) == pts[0]['points'] > 0 and (P >= lo - mg).all() and (P <= hi + mg).all(), (m, len(P), P.min(0), P.max(0), lo, hi))
        fc = [d for k, d in seq if k == 'part_preview' and d['stage'] == 'faces']
        if fc:
            m, P = positions(files[fc[-1]['url']])
            check(f'{key}: the faces preview grows, is a triangle GLB inside the box, no bigger than the part', m == 4 and all(a['faces_done'] <= b['faces_done'] for a, b in zip(fc, fc[1:])) and fc[-1]['faces_done'] <= fc[-1]['faces_total'] and fc[-1]['triangles'] <= done[key]['tris'] and (P >= lo - mg).all() and (P <= hi + mg).all(),
                  [(d['faces_done'], d['faces_total'], d['triangles']) for d in fc] + [done[key]['tris']])
    ev2, _ = run([], {})
    check('a real import: parts that finish within a second send no preview', not any(k == 'part_preview' for k, d in ev2), [d for k, d in ev2 if k == 'part_preview'][:2])
    ev3, _ = run(['--no-preview'], dict(SLD_PREVIEW_AFTER='0', SLD_PREVIEW_EVERY='0'))
    check('--no-preview: none at all', not any(k == 'part_preview' for k, d in ev3) and any(k == 'part_done' for k, d in ev3))
    print('OK' if not fails else f'{fails} FAILED'); sys.exit(1 if fails else 0)
if __name__ == '__main__': main()
