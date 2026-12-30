#!/usr/bin/env python3
"""Local helper for progressive SolidWorks import (see docs/viewer-integration.md).
usage: serve.py [--token T|auto] [--public-url https://tunnel] [--allow-host H] [--replay JOBDIR [--speed X]] [--port 8765] [--origin https://ronclemens.github.io] [--jobs N] [--timeout SEC] [--work DIR]
POST /jobs (raw .sldprt/.sldasm/.zip body, header X-Filename) -> {job}; GET /jobs/<id>/events (SSE); GET /jobs/<id>/parts/<key>.glb;
GET /jobs/<id>/assembly.glb; GET /jobs/<id>/docs/<n>.pdf; GET /jobs/<id>/sheets/<n>.png; POST /jobs/<id>/cancel; GET /health.
Drawing check (docs/drawing-check-api.md): POST /jobs/<id>/checks (JSON {doc|pdf, page, part?, bom_csv?, tol_mm?} or a raw application/pdf body with ?page=N) -> {check}; GET /jobs/<id>/checks/<cid> (status, summary); GET /jobs/<id>/checks/<cid>/annotated.glb|determinacy.md|determinacy.json|results.json. Binds to loopback only."""
import argparse, collections, hashlib, json, os, re, shutil, subprocess, sys, tempfile, threading, time, uuid
from urllib.parse import urlsplit, parse_qs
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
SCHEMA = os.path.join(HERE, 'sch_13006_s_t.txt'); VERSION = '0.2'
import numpy as np
from batch import safe_extract, walk
from asmcache import AsmCache, file_identity, valid_id
def _np(o):
    if hasattr(o, 'tolist'): return o.tolist()
    return str(o)
def part_key(fn): return re.sub(r'[^A-Za-z0-9._-]+', '_', os.path.splitext(fn)[0])
class Job:
    def __init__(s, root, name):
        s.id = uuid.uuid4().hex[:12]; s.dir = os.path.join(root, s.id); os.makedirs(s.dir); s.name = name
        s.events = []; s.cv = threading.Condition(); s.cancel = False; s.procs = set(); s.done = False
        s.ready = {}      # key -> glb path
        s.doc_files = []  # index -> extracted drawing PDF path (see GET /jobs/<id>/docs/<n>.pdf)
        s.preview_files = []  # index -> a stage of a big part's progressive detail (GET /jobs/<id>/previews/<n>.glb, preview.py)
        s.sheet_files = []  # index -> sheet preview PNG of a SolidWorks drawing (see GET /jobs/<id>/sheets/<n>.png and the 'drawings' event)
        s.checks = {}     # drawing checks started on this job: id -> dict (see Server.start_check)
        s.t0 = time.time()
        s.convert_ready = threading.Event()  # set once the client has POSTed /select (or the wait times out)
        s.selected = None                    # None (not yet chosen) | 'all' | set of selected instance ids
        s.last_select_activity = time.time() # bumped by /keepalive while a selection modal is open; see run()
    def emit(s, ev, **data):
        with s.cv:
            s.events.append((ev, data)); s.cv.notify_all()
            try:    # recorded so a finished job can be replayed (--replay) while developing the viewer
                with open(os.path.join(s.dir, 'events.jsonl'), 'a') as f: f.write(json.dumps(dict(t=round(time.time() - s.t0, 3), ev=ev, data=data), default=_np) + '\n')
            except OSError: pass
class Server:
    def __init__(s, a):
        s.a = a; s.root = os.path.abspath(os.path.expanduser(a.work)) if a.work else os.path.join(os.path.expanduser('~'), '.sldprt-re', 'work'); os.makedirs(s.root, exist_ok=True)
        s.cache = os.path.join(s.root, 'cache'); s.jobs = {}; s.lock = threading.Lock()
        s.updir = os.path.join(s.root, 'uploads'); os.makedirs(s.updir, exist_ok=True); s.uploads = {}
        # one numpy thread per worker: N workers x N BLAS threads oversubscribes a laptop and turns slow parts into timeouts
        s.worker_env = dict(os.environ, SLDPRT_CACHE=s.cache, OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1')
        use_ac = getattr(a, 'asm_cache_gb', 0) > 0 and not getattr(a, 'no_cache', False) and not getattr(a, 'replay', None)
        s.ac = AsmCache(os.path.join(s.root, 'asm'), int(a.asm_cache_gb * (1 << 30))) if use_ac else None
        if s.ac: threading.Thread(target=s.ac.evict, daemon=True).start()
        s.pool = None
        if not getattr(a, 'one_shot_workers', False) and not getattr(a, 'replay', None):
            from convpool import ConvPool
            s.pool = ConvPool(max(1, a.jobs), s.worker_env)
    def start_cached(s, ident, filename):
        """an import of a file the helper already has (asked by its identity, see asmcache.py): no upload"""
        with s.lock:
            for j in s.jobs.values():
                if not j.done: s.stop(j)
        s.prune(); j = Job(s.root, filename); j.cached_ident = ident
        with s.lock: s.jobs[j.id] = j
        threading.Thread(target=s.run, args=(j, filename), daemon=True).start(); return j
    def start(s, filename, upload_path):
        with s.lock:
            for j in s.jobs.values():       # one job at a time: a new import cancels the previous one
                if not j.done: s.stop(j)
        s.prune(); j = Job(s.root, filename); shutil.move(upload_path, os.path.join(j.dir, 'upload' + os.path.splitext(filename)[1].lower()))
        with s.lock: s.jobs[j.id] = j
        threading.Thread(target=s.run, args=(j, filename), daemon=True).start(); return j
    # ---- resumable uploads (phone/tunnel path: a dropped connection resumes at the last good byte instead of restarting a 1.4 GB upload)
    def _up(s, uid):
        m = s.uploads.get(uid)
        if m is None:
            try: m = json.load(open(os.path.join(s.updir, uid + '.json'))); s.uploads[uid] = m      # survives a helper restart
            except (OSError, ValueError): return None
        return m
    def upload_new(s, filename, size):
        uid = uuid.uuid4().hex[:16]; m = dict(id=uid, name=filename, size=size); s.uploads[uid] = m
        json.dump(m, open(os.path.join(s.updir, uid + '.json'), 'w')); open(os.path.join(s.updir, uid + '.part'), 'wb').close(); return m
    def upload_offset(s, uid): return os.path.getsize(os.path.join(s.updir, uid + '.part'))
    def upload_done(s, uid):
        m = s._up(uid); part = os.path.join(s.updir, uid + '.part')
        if s.upload_offset(uid) != m['size']: raise ValueError('incomplete: have %d of %d bytes' % (s.upload_offset(uid), m['size']))
        j = s.start(m['name'], part); s.uploads.pop(uid, None)
        try: os.remove(os.path.join(s.updir, uid + '.json'))
        except OSError: pass
        return j
    # ---- import from a URL (e.g. a GitHub release asset): the helper downloads it, the phone never uploads 1.4 GB
    def url_ok(s, url):
        from urllib.parse import urlsplit
        import ipaddress, socket
        u = urlsplit(url)
        if u.scheme != 'https' or not u.hostname: return 'only https URLs are accepted'
        h = u.hostname.lower()
        if not any(h == a or h.endswith('.' + a) for a in s.a.allow_host): return 'host %s is not allowed (see --allow-host)' % h
        try:
            for fam, _, _, _, sa in socket.getaddrinfo(h, u.port or 443):
                ip = ipaddress.ip_address(sa[0])
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved: return 'host resolves to a private address'
        except OSError as e: return 'cannot resolve host: %s' % e
        return None
    def start_url(s, url, filename):
        with s.lock:
            for j in s.jobs.values():
                if not j.done: s.stop(j)
        s.prune(); j = Job(s.root, filename); j.pending_url = True
        with s.lock: s.jobs[j.id] = j
        def go():
            import urllib.request, urllib.error
            dest = os.path.join(j.dir, 'download')
            try:
                j.emit('download', loaded=0, total=0, url=url)
                req = urllib.request.Request(url, headers={'User-Agent': 'sldprt-re-helper'})
                class Guard(urllib.request.HTTPRedirectHandler):      # a GitHub asset URL redirects to a CDN host: every hop must pass the same checks
                    def redirect_request(self, rq, fp, code, msg, hdrs, newurl):
                        bad = s.url_ok(newurl) if url.startswith('https') else None
                        if bad: raise urllib.error.URLError('redirect refused: ' + bad)
                        return super().redirect_request(rq, fp, code, msg, hdrs, newurl)
                with urllib.request.build_opener(Guard).open(req, timeout=60) as r, open(dest, 'wb') as f:
                    total = int(r.headers.get('Content-Length') or 0); got = 0; last = 0.0
                    while True:
                        if j.cancel: raise RuntimeError('cancelled')
                        b = r.read(1 << 20)
                        if not b: break
                        f.write(b); got += len(b)
                        if time.time() - last > 1.0: last = time.time(); j.emit('download', loaded=got, total=total, url=url)
                j.emit('download', loaded=got, total=total or got, url=url)
            except Exception as e:
                j.emit('job_done', ok=False, error='download_failed: ' + str(e)[:150], cancelled=j.cancel, seconds=round(time.time() - j.t0, 1)); j.done = True; return
            shutil.move(dest, os.path.join(j.dir, 'upload' + os.path.splitext(filename)[1].lower()))
            s.run(j, filename)
        threading.Thread(target=go, daemon=True).start(); return j
    def job_list(s):
        return [dict(id=j.id, name=j.name, done=j.done, events=len(j.events), started=round(j.t0), parts_ready=len(j.ready)) for j in sorted(s.jobs.values(), key=lambda j: j.t0, reverse=True)]
    def prune(s, keep=2):
        """The work dir is persistent now (cache survives restarts), so old jobs must not pile up: each holds the extracted ZIP."""
        done = sorted((j for j in s.jobs.values() if j.done), key=lambda j: j.t0, reverse=True)
        for j in done[keep:]:
            shutil.rmtree(j.dir, ignore_errors=True); s.jobs.pop(j.id, None)
    def start_replay(s):
        """A job whose events and part GLBs come from a recorded job directory (no conversion runs)."""
        with s.lock:
            for j in s.jobs.values():
                if not j.done: s.stop(j)
        j = Job(s.root, 'replay'); src = s.a.replay
        sd = os.path.join(src, 'sheets')
        if os.path.isdir(sd): j.sheet_files = [os.path.join(sd, f) for f in sorted(os.listdir(sd), key=lambda f: int(os.path.splitext(f)[0]) if os.path.splitext(f)[0].isdigit() else 1 << 30) if f.lower().endswith('.png')]
        with s.lock: s.jobs[j.id] = j
        def go():
            try:
                rec = [json.loads(l) for l in open(os.path.join(src, 'events.jsonl'))]; last = 0.0
                for r in rec:
                    if j.cancel: break
                    time.sleep(min(max(0.0, r['t'] - last) / max(s.a.speed, 1e-6), 3.0)); last = r['t']
                    d = dict(r['data'])
                    if r['ev'] == 'part_done':
                        j.ready[d['key']] = os.path.join(src, 'parts', d['key'] + '.glb'); d['url'] = f'/jobs/{j.id}/parts/{d["key"]}.glb'
                    if r['ev'] == 'job_done' and j.cancel: d['cancelled'] = True
                    j.emit(r['ev'], **d)
            finally: j.done = True
        threading.Thread(target=go, daemon=True).start(); return j
    # ---- drawing check: link one sheet of a vector PDF drawing to the job's model (drawing_check.py, run as a subprocess so a hung read can be killed)
    CHECK_FILES = ('annotated.glb', 'determinacy.md', 'determinacy.json', 'results.json')
    def check_model(s, j, part):
        """the GLB to check against: one converted part (key as in the 'part_done' events), or the whole assembly; raises ValueError with a message for the caller"""
        if part:
            path = j.ready.get(part)
            if not path or not os.path.exists(path): raise ValueError('unknown or unfinished part ' + repr(part))
            return path
        if not j.done: raise ValueError('the conversion has not finished: give "part" or wait for job_done')
        if not getattr(j, 'inst', None): raise ValueError('this job has no assembly: give "part" (a converted part key)')
        return s.assembly_glb(j)
    def start_check(s, j, pdf, page, part=None, bom_csv=None, tol_mm=0.25, source=None):
        with s.lock:
            if any(c['state'] == 'running' for c in j.checks.values()): raise RuntimeError('a drawing check is already running on this job')
            cid = uuid.uuid4().hex[:10]; c = dict(id=cid, state='running', step='queued', page=page, part=part, error=None, summary=None, t0=time.time(), dir=os.path.join(j.dir, 'checks', cid)); j.checks[cid] = c
        os.makedirs(c['dir'], exist_ok=True)
        def go():
            try:
                glb = s.check_model(j, part)
                cmd = [sys.executable, '-E', os.path.join(HERE, 'drawing_check.py'), pdf, str(page), glb, c['dir'], '--tol-mm', str(tol_mm)] + (['--source', source] if source else [])
                if bom_csv: bp = os.path.join(c['dir'], 'bom_in.csv'); open(bp, 'w', newline='').write(bom_csv); cmd += ['--bom', bp]
                pr = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True); j.procs.add(pr)
                timer = threading.Timer(s.a.check_timeout, lambda: pr.kill()); timer.start()
                try:
                    for line in pr.stdout:
                        k, _, rest = line.rstrip('\n').partition(' ')
                        if k == 'STEP': c['step'] = rest
                        elif k == 'RESULT': c['summary'] = json.loads(rest)
                        elif k == 'ERROR': code, _, msg = rest.partition(' '); c['error'] = dict(code=code, message=msg)
                    pr.wait(); err = pr.stderr.read()
                finally: timer.cancel(); j.procs.discard(pr)
                if j.cancel: c['state'] = 'cancelled'
                elif c['summary']: c['state'] = 'done'
                else:
                    if not c['error']:     # killed by the timeout, or crashed without a message
                        c['error'] = dict(code='timeout' if pr.returncode in (-9, -15) else 'crashed', message='the check took longer than %ds and was stopped' % s.a.check_timeout if pr.returncode in (-9, -15) else 'the check stopped unexpectedly (%s)' % (err.strip().splitlines()[-1][:160] if err.strip() else 'no message'))
                    c['state'] = 'error'
            except ValueError as e: c['error'] = dict(code='bad-request', message=str(e)); c['state'] = 'error'
            except Exception as e: c['error'] = dict(code='failed', message=type(e).__name__ + ': ' + str(e)[:160]); c['state'] = 'error'
            finally: c['step'] = c['state']
        threading.Thread(target=go, daemon=True).start(); return c
    def check_status(s, j, c): return dict(id=c['id'], state=c['state'], step=c['step'], page=c['page'], part=c['part'], error=c['error'], summary=c['summary'], seconds=round(time.time() - c['t0'], 1), files=[f for f in s.CHECK_FILES if os.path.exists(os.path.join(c['dir'], f))] if c['state'] == 'done' else [])
    def extract_drawings(s, j, src):
        """SolidWorks drawings (.SLDDRW) in the upload: a preview image per sheet plus the models each references.
        Runs alongside the conversion and reports with one 'drawings' event when done: key (same normalization as
        part_key, so the viewer matches it to a part or assembly by name), filename, sheets [{idx, name, w, h, nativeSize?}]
        (idx addresses GET /jobs/<id>/sheets/<idx>.png; nativeSize is the best-effort sheet size read from the file, see slddrw.py), refs (part_key of each referenced model)."""
        try:
            files = walk(src, '.slddrw')
            if not files: return
            from slddrw import read_drawing, png_size
            sdir = os.path.join(j.dir, 'sheets'); os.makedirs(sdir, exist_ok=True)
            out = []
            for f in files:
                if j.cancel: return
                try: d = read_drawing(f)
                except Exception: continue
                sheets = []
                for k, (name, png) in enumerate(d['sheets']):
                    idx = len(j.sheet_files); path = os.path.join(sdir, '%d.png' % idx)
                    with open(path, 'wb') as fh: fh.write(png)
                    j.sheet_files.append(path); w, h = png_size(png)
                    sz = d.get('sizes') or []; ns = sz[k] if k < len(sz) else None
                    sheets.append(dict(idx=idx, name=name, w=w, h=h, **({'nativeSize': ns} if ns else {})))
                if sheets: out.append(dict(key=part_key(os.path.basename(f)), filename=os.path.basename(f), sheets=sheets, refs=[part_key(r) for r in d['refs']]))
            if out: j.emit('drawings', drawings=out)
        except Exception: pass     # a drawing the reader cannot make sense of must never affect the import
    def extract_properties(s, j, files):
        """Runs alongside the conversion and reports the file properties (see props.py) in 'properties' events, 200 files at a time:
        {files: {key: record}} with the same key normalization as part_key, so the viewer matches a record to a part or sub-assembly by key
        exactly as it does 'docs'. A file with no properties streams (older OLE2 format) simply has no entry."""
        try:
            from props import read_properties
            batch = {}
            for f in files:
                if j.cancel: return
                try: rec = read_properties(f)
                except Exception: continue
                if rec: batch[part_key(os.path.basename(f))] = rec
                if len(batch) >= 200: j.emit('properties', files=batch); batch = {}
            if batch: j.emit('properties', files=batch)
        except Exception: pass     # a file the reader cannot make sense of must never affect the import
    def stop(s, j):
        j.cancel = True
        j.convert_ready.set()   # wake run() immediately if it's paused waiting on a /select that will now never come
        for p in list(j.procs):
            try: p.kill()
            except Exception: pass
    def select(s, j, body):
        """Resolves the pause inserted after 'plan' (see run()): `body` is {"all": true} or
        {"instance_ids": [...]} naming the leaf (non-assembly) instances to actually convert.
        Only the first call counts -- a job proceeds exactly once past this gate."""
        if j.done or j.convert_ready.is_set(): return False
        ids = body.get('instance_ids')
        j.selected = 'all' if body.get('all') or ids is None else set(ids)
        j.convert_ready.set()
        return True
    def keepalive(s, j):
        """Bumped periodically by the page while its 'choose what to load' modal is open (see
        run()'s wait loop below): lets a real person take as long as they need to pick through a
        huge instance list without a fixed --select-timeout firing out from under them, while a
        genuinely abandoned tab (closed, crashed, or that never opened a modal to begin with)
        still converges on the fail-open default after that long with no pings at all."""
        if j.done or j.convert_ready.is_set(): return False
        j.last_select_activity = time.time()
        return True
    # ---- plan (instances placed from the component tree, no geometry needed)
    def plan(s, j, files, asms):
        from sldcont import read_streams
        from sldasm2glb import parse_tree, flatten_instances
        from batch import top_level
        idx = {}
        for f in files: idx.setdefault(os.path.basename(f).lower(), f)
        inst = []; parts = {}; missing = set(); j.used_asms = []; j.skipped = []; j.dup_hidden = []
        for asm in sorted(top_level(asms), key=os.path.getsize, reverse=True):
            st = read_streams(asm)
            if 'swXmlContents/COMPINSTANCETREE' not in st: j.skipped.append(dict(file=os.path.basename(asm), reason='ole2' if open(asm, 'rb').read(4) == b'\xd0\xcf\x11\xe0' else 'no_component_tree')); continue
            j.used_asms.append(asm); seen_pose = {}    # poses are compared within one top-level assembly only
            _, models, _ = parse_tree(st['swXmlContents/COMPINSTANCETREE'])
            me = os.path.basename(asm).lower()
            root = [m for m in models.values() if m['file'] and m['file'].lower() == me and m['refs']]
            root = root[0] if root else max(models.values(), key=lambda m: len(m['refs']))
            bbox = {m['file']: m['bbox'] for m in models.values() if m['file']}
            prefix = os.path.splitext(os.path.basename(asm))[0]
            # path_to_key maps each node's OWN relative path (as flatten_instances returns it,
            # not yet prefixed with the top assembly's name) to its own part-number-equivalent
            # key -- '' is the top assembly itself, so a direct child's "next higher assembly"
            # (nha) is the top assembly's own key, looked up via its parent's relative path.
            path_to_key = {'': part_key(os.path.basename(asm))}
            for it in flatten_instances(models, root['id']):
                is_asm = bool(it.get('assembly')) or it['part'] is None
                fn = it['file'] if is_asm else it['part'] + '.SLDPRT'
                key = part_key(fn)
                parent_rel = '/'.join(it['path'].split('/')[:-1])
                nha = path_to_key.get(parent_rel)
                path_to_key[it['path']] = key
                level = it['path'].count('/') + 1  # 1 = direct child of the top assembly
                full_path = prefix + '/' + it['path']
                name = it['path'].rsplit('/', 1)[-1]
                if is_asm:
                    inst.append(dict(id=len(inst), path=full_path, part=None, assembly=True, key=key, name=name,
                                     nha=nha, level=level, hidden=bool(it['hidden']), suppressed=bool(it['suppressed']), config=it.get('cfg')))
                    continue
                path = idx.get(fn.lower()) or idx.get(re.sub(r'^copy[_ ]of[_ ]', '', fn, flags=re.I).lower())    # 'Copy_of_X.SLDPRT' absent from the zip: the original X is the same part
                bb_ = bbox.get(fn)
                if path is None: missing.add(fn); parts.setdefault(key, dict(key=key, file=fn, path=None, bytes=0))
                else: parts.setdefault(key, dict(key=key, file=fn, path=path, bytes=os.path.getsize(path), bbox=np.array(bb_).reshape(2, 3).tolist() if bb_ and len(bb_) == 6 else None))
                M = np.asarray(it['M']); bb = bbox.get(fn); world = None
                # one component placed twice at the very same pose (a per-configuration copy, a duplicate <n>) is one physical part: keep the first
                pose = (key, bool(it['suppressed']), bool(it['hidden']), tuple(np.round(M.reshape(-1), 6)))
                if pose in seen_pose: j.dup_hidden.append(dict(part=key, kept=seen_pose[pose], hidden=full_path)); continue
                seen_pose[pose] = full_path
                if bb and len(bb) == 6:
                    c = np.array([[x, y, z, 1.0] for x in (bb[0], bb[3]) for y in (bb[1], bb[4]) for z in (bb[2], bb[5])]) @ M
                    world = [c[:, :3].min(0).tolist(), c[:, :3].max(0).tolist()]
                inst.append(dict(id=len(inst), path=full_path, part=key, name=name, nha=nha, level=level, matrix=M.reshape(-1).tolist(), bbox=world,
                                 hidden=bool(it['hidden']), suppressed=bool(it['suppressed']), config=it.get('cfg')))
        return inst, parts, sorted(missing)
    # ---- the import itself
    def wait_select(s, j):
        """the pause after 'plan' for the viewer's "choose what to load" modal; returns False when the job was cancelled meanwhile"""
        # A single flat wait can't tell "genuinely abandoned" from "a person still has the
        # 'choose what to load' modal open but got pulled away for a while" -- no fixed
        # --select-timeout is ever long enough for every real interruption, and picking a
        # bigger one just makes a truly abandoned tab wait that much longer to fail open. So
        # instead this re-checks in short slices against last_select_activity, which /keepalive
        # bumps while that modal is actually on screen: real engagement (even just having the
        # page open and pinging) keeps pushing the deadline out indefinitely, while a tab that
        # never sends a ping at all -- closed, crashed, or an older viewer that doesn't know
        # about /keepalive -- still converges on the configured timeout exactly as before.
        j.last_select_activity = time.time()
        while True:
            remaining = s.a.select_timeout - (time.time() - j.last_select_activity)
            if remaining <= 0: break                        # idle (no answer, no keepalive) for the full timeout: fail open for real
            if j.convert_ready.wait(min(remaining, 30)): break  # explicit /select or cancel arrived
        # Event.wait(timeout) timing out does NOT set the event -- only .set() does. Without
        # this, a /select that arrives after the timeout already fired would still find
        # convert_ready unset, pass S.select()'s "already closed?" check, and get a
        # misleading {ok: true} back even though this thread already read j.selected and
        # moved on; the late answer would be silently ignored despite claiming success. This
        # closes the gate for real the moment the wait is over, by whichever path it ended.
        j.convert_ready.set()
        if j.cancel:
            j.emit('job_done', ok=False, error='cancelled', cancelled=True, seconds=round(time.time() - j.t0, 1)); return False
        return True
    def chosen_instances(s, j, inst):
        leaf_ids = {i['id'] for i in inst if i['part']}
        sel = j.selected if j.selected is not None else 'all'  # no answer within the timeout: fail open, convert everything
        chosen = leaf_ids if sel == 'all' else (leaf_ids & sel)
        j.emit('convert_started', instances_selected=len(chosen), instances_total=len(leaf_ids))
        # Everything below this point only ever dealt with real (non-assembly) instances --
        # dropping deselected leaves and every assembly row here keeps that true.
        return [i for i in inst if i['id'] in chosen]
    def convert_parts(s, j, inst, todo, counts):
        """convert `todo` (part records with a path) and report each as it finishes; counts['ok'|'bad'] are updated"""
        lk = threading.Lock(); retry = []
        os.makedirs(os.path.join(j.dir, 'parts'), exist_ok=True)
        def convert_one(p, out, timeout):
            if s.pool:      # a persistent worker (convpool.py): no interpreter start or imports per part
                return s.pool.run(p['path'], SCHEMA, out, p.get('bbox'), timeout, on_proc=j.procs.add, off_proc=j.procs.discard,
                                  on_preview=None if getattr(s.a, 'no_preview', False) else (lambda pv: s.preview(j, p['key'], pv)))
            # -E (not -I): -I also drops the user site-packages dir, which is where a
            # venv-less `pip install --user numpy scipy` (our own Windows setup script)
            # puts them -- under -I those imports 404 even though serve.py's own process
            # (started without -I) can see them fine. -E alone still ignores every PYTHON*
            # env var this subprocess would otherwise inherit.
            pr = subprocess.Popen([sys.executable, '-E', os.path.join(HERE, 'warm.py'), p['path'], SCHEMA, out, json.dumps(p.get('bbox'))], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=s.worker_env)
            j.procs.add(pr)
            try: so, se = pr.communicate(timeout=timeout)
            except subprocess.TimeoutExpired: pr.kill(); pr.communicate(); res = dict(ok=False, error='timeout')
            else: res = json.loads(so.strip().splitlines()[-1]) if so.strip() else dict(ok=False, error='crashed: ' + se[-120:])
            j.procs.discard(pr); return res
        def work(p, timeout=None, last=False):
            if j.cancel: return
            out = os.path.join(j.dir, 'parts', p['key'] + '.glb'); j.emit('part_started', key=p['key']); t1 = time.time()
            try: res = convert_one(p, out, timeout or s.a.timeout)
            except Exception as e: res = dict(ok=False, error='error:' + repr(e)[:100])
            if j.cancel: return
            if res.get('error') == 'timeout' and not last:      # slow machine, not a broken part: retried below with more time and less contention
                retry.append(p); j.emit('part_retry', key=p['key'], after_s=round(time.time() - t1)); return
            with lk:
                if res.get('ok'): counts['ok'] += 1; j.ready[p['key']] = out
                else: counts['bad'] += 1
            if res.get('ok'):
                j.emit('part_done', key=p['key'], url=f'/jobs/{j.id}/parts/{p["key"]}.glb', tris=res['tris'], failed_faces=res['failed_faces'], sec=res['sec'])
                if res.get('features'):
                    try: j.emit('part_features', key=p['key'], features=json.load(open(out + '.features.json')))
                    except Exception: pass
            # (0.1 sent this part_failed also after the part_done of a part with no features: the viewer then drew it as failed)
            else: j.emit('part_failed', key=p['key'], reason=res.get('error', 'error'), **({'class': res['class']} if res.get('class') else {}))
            s.progress(j, inst, counts)
        # Order (--order): 'small-first' (default) shows the most parts soonest. 'mixed' (a third of the workers start on the biggest parts)
        # was measured on Hydro (docs/perf-helper.md): it ends at the same time (the end is set by the total work, which the biggest part
        # fits inside) and shows parts later (90% at 655 s instead of 492 s), so it is not the default.
        order = getattr(s.a, 'order', 'small-first'); dq = collections.deque(todo); dl = threading.Lock(); n = max(1, s.a.jobs)
        big = 0 if order == 'small-first' or n == 1 and order == 'mixed' else n if order == 'big-first' else max(1, n // 3)
        def runner(from_big):
            while not j.cancel:
                with dl:
                    if not dq: return
                    p = dq.pop() if from_big else dq.popleft()
                work(p)
        ts = [threading.Thread(target=runner, args=(k < big,), daemon=True) for k in range(n)]
        for t in ts: t.start()
        for t in ts: t.join()
        if retry and not j.cancel:
            with ThreadPoolExecutor(max(1, s.a.jobs // 2)) as ex: list(ex.map(lambda p: work(p, s.a.timeout * s.a.retry_factor, True), sorted(retry, key=lambda p: p['bytes'])))
    def preview(s, j, key, pv):
        """a stage of a big part's progressive detail (preview.py): points, then faces; the solid follows as part_done"""
        if j.cancel or key in j.ready: return
        with j.cv: n = len(j.preview_files); j.preview_files.append(pv['file'])
        j.emit('part_preview', key=key, url=f'/jobs/{j.id}/previews/{n}.glb', **{k: v for k, v in pv.items() if k != 'file'})
    def progress(s, j, inst, counts):
        ready = [i for i in inst if i['part'] in j.ready]
        j.emit('progress', parts_done=counts['ok'] + counts['bad'], parts_total=counts['total'], instances_ready=len(ready), instances_total=len(inst), elapsed_s=round(time.time() - j.t0, 1))
    def emit_mates(s, j, asm):
        try:
            from sldasm_mates import build_report
            os.environ['SLD_SEARCH_ROOT'] = os.path.join(j.dir, 'src')    # mate resolution reads part faces: it must find parts and virtual components too
            rep = build_report(asm, SCHEMA)
            j.emit('mates', **json.loads(json.dumps(dict(joints=rep['joints'], mates=[{k: m[k] for k in ('name', 'type', 'entities', 'params', 'check') if k in m} for m in rep['mates']]), default=_np)))
        except Exception as e: j.emit('mates_unavailable', reason=repr(e)[:150])
    def unpack(s, j, source, filename):
        """the upload into <job>/src (ZIP extracted, or the one file copied), virtual components written out; returns (files, asms, vrep)"""
        src = os.path.join(j.dir, 'src'); os.makedirs(src, exist_ok=True)
        if source.lower().endswith('.zip'): safe_extract(source, src)
        else: shutil.copy(source, os.path.join(src, filename))
        asms = walk(src, '.sldasm'); vrep = dict(written=[], unmatched=[], ambiguous=[])
        if asms:
            from virtualcomp import materialize   # virtual components are embedded in their assembly: write them out as ordinary parts
            vrep = materialize(src, log=lambda *a: None)
        j.src = src
        return walk(src, '.sldprt') + asms, asms, vrep
    def run(s, j, filename):
        try:
            ext = os.path.splitext(filename)[1].lower(); up = os.path.join(j.dir, 'upload' + ext)
            ident = getattr(j, 'cached_ident', None) or (file_identity(up) if s.ac else None)
            hit = s.ac.get(ident) if (s.ac and ident) else None
            if hit:
                if os.path.exists(up): os.remove(up)     # the same file is already kept with its entry
                return s.run_cached(j, filename, ident, hit)
            if getattr(j, 'cached_ident', None):        # asked to start from a cache entry that is gone: the viewer uploads instead
                j.emit('job_done', ok=False, error='not_cached', seconds=round(time.time() - j.t0, 1)); return
            if s.ac:    # a new entry keeps the upload as its source (a move): the next open of this file skips the upload and the conversion
                source = os.path.join(s.ac.begin(ident, filename, up), 'source' + ext); j.ac_ident = ident
            else: source = up
            files, asms, vrep = s.unpack(j, source, filename)
            if not s.ac: os.remove(up)    # the extracted copy is all that is needed; a 1.4 GB upload would otherwise stay on disk
            if asms: inst, parts, missing = s.plan(j, files, asms)
            else:    # standalone parts: one identity instance each
                inst, parts, missing = [], {}, []
                for f in files:
                    k = part_key(os.path.basename(f)); nm = os.path.splitext(os.path.basename(f))[0]
                    parts[k] = dict(key=k, file=os.path.basename(f), path=f, bytes=os.path.getsize(f))
                    inst.append(dict(id=len(inst), path=nm, part=k, name=nm, nha=None, level=1, matrix=np.eye(4).reshape(-1).tolist(), bbox=None, hidden=False, suppressed=False))
            j.parts = parts
            # Drawing PDFs a Pack-and-Go bundled alongside the model: matched to a part purely by
            # filename stem (same normalization as part_key() uses for .SLDPRT files), since that's
            # the only link available -- there is no cross-reference for this in the component tree
            # itself. Index-addressed rather than keyed in the URL so an arbitrary/duplicate PDF
            # filename never needs its own sanitizing; the key->filename mapping is for the viewer
            # to label and, on a collision, let the user pick among several candidates.
            pdfs = walk(j.src, '.pdf'); j.doc_files = pdfs
            dthreads = [threading.Thread(target=s.extract_drawings, args=(j, j.src), daemon=True), threading.Thread(target=s.extract_properties, args=(j, files), daemon=True)]
            for t in dthreads: t.start()
            j.side_threads = dthreads
            docs = {}
            for i, p in enumerate(pdfs): docs.setdefault(part_key(os.path.basename(p)), []).append(dict(idx=i, filename=os.path.basename(p)))
            # Diagnostic for "why is everything level 1": straight from the XML, not a guess --
            # how many .sldasm files the zip actually contained, which of those plan() actually
            # walked as a top-level assembly (j.used_asms, set inside plan() itself -- empty for
            # the standalone-parts branch above), and how many of the references found while
            # walking them resolved to another .sldasm (sub-assembly) vs. a leaf .sldprt. If
            # assembly_refs comes back 0 against a real, present .sldasm, the component tree
            # itself has no sub-assembly nesting to find -- not a parsing bug.
            assembly_refs = sum(1 for i in inst if i.get('assembly'))
            # Pause after 'plan' for the viewer's "pick which assemblies/parts to load" modal (large
            # imports only -- the viewer decides, this just waits): the client already has the
            # full instance/part list from the 'plan' event, so this only needs to hear back which
            # instance ids to actually convert. A client that never answers (closed tab, older
            # viewer) does not hang the job forever: see wait_select().
            j.emit('plan', name=os.path.splitext(filename)[0], instances=inst, parts=[{k: v for k, v in p.items() if k not in ('path', 'bbox')} for p in parts.values()], missing=missing, skipped=getattr(j, 'skipped', []), duplicates_hidden=j.dup_hidden if asms else [], virtual=dict(written=len(vrep['written']), unmatched=vrep['unmatched'], ambiguous=[a['name'] for a in vrep['ambiguous']]), docs=docs,
                   sldasm_files_found=len(asms), top_level_assemblies=[os.path.basename(a) for a in getattr(j, 'used_asms', [])], assembly_refs=assembly_refs, part_refs=len(inst) - assembly_refs)
            if not s.wait_select(j):
                if getattr(j, 'ac_ident', None): s.save_cache(j)    # the plan is still worth keeping
                return
            inst = s.chosen_instances(j, inst)
            need = {i['part'] for i in inst if not i['suppressed']}
            todo = sorted((parts[k] for k in need if parts[k]['path']), key=lambda p: p['bytes'])
            for k in need:
                if not parts[k]['path']: j.emit('part_failed', key=k, reason='missing_file')
            counts = dict(ok=0, bad=len(need) - len(todo), total=len(need))
            # the mates report reads the assembly and its parts' faces on its own: it runs alongside the conversion (on the core --jobs leaves free)
            # instead of after the last part, where it added a minute to every Hydro import
            mt = threading.Thread(target=s.emit_mates, args=(j, max(j.used_asms, key=os.path.getsize)), daemon=True) if getattr(j, 'used_asms', None) else None
            if mt: mt.start()
            s.convert_parts(j, inst, todo, counts)
            j.inst = inst
            if mt: mt.join()
            if getattr(j, 'ac_ident', None): s.save_cache(j)    # before job_done: a viewer that opens the file again right away finds it
            j.emit('job_done', ok=counts['bad'] == 0, parts_ok=counts['ok'], parts_failed=counts['bad'], cancelled=j.cancel, seconds=round(time.time() - j.t0, 1))
        except Exception as e:
            if getattr(j, 'ac_ident', None) and not getattr(j, 'cached', False): s.ac.drop(j.ac_ident)     # a broken import is not worth replaying
            j.emit('job_done', ok=False, error=repr(e)[:200], cancelled=j.cancel, seconds=round(time.time() - j.t0, 1))
        finally: j.done = True
    def run_cached(s, j, filename, ident, m):
        """a second open of a file the cache has: the recorded plan, drawings, properties, mates and part GLBs at once;
        only parts it does not have yet (left out of the earlier selection) are converted, from the kept source"""
        d = s.ac.dir(ident); j.ac_ident = ident; j.cached = True
        threading.Thread(target=s.ac.evict, kwargs=dict(keep={ident}), daemon=True).start()     # a lowered --asm-cache-gb applies from the next open
        j.doc_files = [os.path.join(d, 'docs', '%d.pdf' % i) for i in range(m.get('docs_n', 0))]
        j.sheet_files = [os.path.join(d, 'sheets', '%d.png' % i) for i in range(m.get('sheets_n', 0))]
        if m.get('drawings'): j.emit('drawings', drawings=m['drawings'])
        for b in m.get('properties') or []: j.emit('properties', files=b)
        j.emit('plan', **dict(m['plan'], name=os.path.splitext(filename)[0], cached=True))
        info = m.get('partinfo') or {}
        j.parts = {k: dict(key=k, file=v.get('file'), path=None, rel=v.get('rel'), bytes=v.get('bytes', 0), bbox=v.get('bbox')) for k, v in info.items()}
        if not s.wait_select(j): return
        inst = s.chosen_instances(j, m['plan']['instances']); j.inst = inst
        need = {i['part'] for i in inst if not i['suppressed']}
        counts = dict(ok=0, bad=0, total=len(need)); todo = []
        for k in sorted(need):
            r = m['parts'].get(k); glb = os.path.join(d, 'parts', k + '.glb')
            if r and r.get('ok') and os.path.exists(glb):
                counts['ok'] += 1; j.ready[k] = glb
                j.emit('part_done', key=k, url=f'/jobs/{j.id}/parts/{k}.glb', tris=r['tris'], failed_faces=r['failed_faces'], sec=r.get('sec', 0), cached=True)
                if os.path.exists(glb + '.features.json'):
                    try: j.emit('part_features', key=k, features=json.load(open(glb + '.features.json')))
                    except Exception: pass
                s.progress(j, inst, counts)
            elif r and not r.get('ok'):
                counts['bad'] += 1; j.emit('part_failed', key=k, reason=r.get('reason', 'error'), **({'class': r['class']} if r.get('class') else {})); s.progress(j, inst, counts)
            else: todo.append(k)
        has_mates = 'mates' in m or 'mates_unavailable' in m
        if (todo or (m.get('main_asm') and not has_mates)) and not j.cancel:
            s.ensure_src(j)
            recs = []
            for k in todo:
                p = j.parts.get(k)
                if p and p.get('path'): recs.append(p)
                else: counts['bad'] += 1; j.emit('part_failed', key=k, reason='missing_file')
            s.convert_parts(j, inst, sorted(recs, key=lambda p: p['bytes']), counts)
        if not j.cancel:
            if 'mates' in m: j.emit('mates', **m['mates'])
            elif 'mates_unavailable' in m: j.emit('mates_unavailable', **m['mates_unavailable'])
            elif m.get('main_asm'): s.emit_mates(j, os.path.join(j.src, m['main_asm']))
        if todo or not has_mates: s.save_cache(j)        # what this open added (parts left out before, the mates)
        j.emit('job_done', ok=counts['bad'] == 0, parts_ok=counts['ok'], parts_failed=counts['bad'], cancelled=j.cancel, seconds=round(time.time() - j.t0, 1), cached=True, converted=len(todo))
    def ensure_src(s, j):
        """a cache-hit job's source, extracted on first need (parts to convert, mates, assembly.glb)"""
        with j.cv:
            if getattr(j, 'src', None): return
        m = s.ac.get(j.ac_ident); s.unpack(j, s.ac.source(j.ac_ident, m), m['filename'])
        for p in j.parts.values():
            if p.get('rel'): p['path'] = os.path.join(j.src, p['rel'])
    def save_cache(s, j):
        """what this job produced goes into its cache entry (merged with what an earlier open put there)"""
        try:
            ident = j.ac_ident; d = s.ac.dir(ident); ev = list(j.events)
            plan = next((dd for e, dd in ev if e == 'plan'), None)
            if plan is None: return s.ac.drop(ident)        # failed before planning: nothing worth keeping
            for t in getattr(j, 'side_threads', []): t.join(timeout=600)
            ev = list(j.events)
            res = {}; feats = {}
            for e, dd in ev:
                if e == 'part_done' and dd['key'] in j.ready: res[dd['key']] = dict(ok=True, tris=dd['tris'], failed_faces=dd['failed_faces'], sec=dd.get('sec', 0))
                elif e == 'part_failed' and dd['key'] not in j.ready and not re.match(r'^(timeout|crashed|error:|worker:|cancel)', str(dd.get('reason', ''))):
                    res[dd['key']] = dict(ok=False, reason=dd.get('reason'), **({'class': dd['class']} if dd.get('class') else {}))
            os.makedirs(os.path.join(d, 'parts'), exist_ok=True)
            for k, r in res.items():
                if not r['ok']: continue
                dst = os.path.join(d, 'parts', k + '.glb'); src = j.ready[k]
                if os.path.abspath(src) == os.path.abspath(dst): continue
                for a, b in ((src, dst), (src + '.features.json', dst + '.features.json')):
                    if not os.path.exists(a): continue
                    try:
                        if os.path.exists(b): os.remove(b)
                        os.link(a, b)        # same disk: no copy
                    except OSError: shutil.copyfile(a, b)
            def put(m):
                if not getattr(j, 'cached', False):
                    src_root = getattr(j, 'src', None)
                    m['plan'] = {k: v for k, v in plan.items() if k not in ('name', 'cached')}
                    m['partinfo'] = {k: dict(file=p.get('file'), rel=os.path.relpath(p['path'], src_root) if p.get('path') and src_root else None, bytes=p.get('bytes', 0), bbox=p.get('bbox')) for k, p in getattr(j, 'parts', {}).items()}
                    if getattr(j, 'used_asms', None): m['main_asm'] = os.path.relpath(max(j.used_asms, key=os.path.getsize), src_root)
                    os.makedirs(os.path.join(d, 'docs'), exist_ok=True); os.makedirs(os.path.join(d, 'sheets'), exist_ok=True)
                    for i, f in enumerate(j.doc_files): shutil.copyfile(f, os.path.join(d, 'docs', '%d.pdf' % i))
                    for i, f in enumerate(j.sheet_files): shutil.copyfile(f, os.path.join(d, 'sheets', '%d.png' % i))
                    m['docs_n'] = len(j.doc_files); m['sheets_n'] = len(j.sheet_files)
                    m['drawings'] = next((dd['drawings'] for e, dd in ev if e == 'drawings'), None)
                    m['properties'] = [dd['files'] for e, dd in ev if e == 'properties']
                for e, dd in ev:
                    if e in ('mates', 'mates_unavailable') and e not in m: m[e] = dd
                m['parts'].update(res)
            s.ac.update(ident, put); s.ac.evict(keep={ident})
        except Exception as e:
            print('assembly cache: not saved:', repr(e)[:200], file=sys.stderr, flush=True)
    def assembly_glb(s, j):
        from sldprt2glb import load_part
        from export import write_glb_scene
        if getattr(j, 'cached', False): s.ensure_src(j)
        os.environ['SLDPRT_CACHE'] = s.cache; parts = {}; kids = []
        for i in getattr(j, 'inst', []):
            if i['suppressed'] or i['part'] not in j.ready: continue
            if i['part'] not in parts:
                bb = j.parts[i['part']].get('bbox')    # same recorded-box hint (and so the same cache entry) as the conversion step
                P, N, I, c, _ = load_part(j.parts[i['part']]['path'], SCHEMA, bbox=tuple(map(tuple, bb)) if bb else None); parts[i['part']] = (P, N, I, c)
            kids.append(dict(name=i['path'].split('/')[-1], matrix=np.array(i['matrix']).reshape(4, 4), part=i['part']))
        out = os.path.join(j.dir, 'assembly.glb'); write_glb_scene(out, parts, dict(name=j.name, children=kids), os.path.splitext(j.name)[0]); return out
def make_handler(S):
    class H(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def log_message(self, *a): pass
        def _cors(self):
            o = self.headers.get('Origin', '')
            if o in S.a.origins or re.match(r'^http://(localhost|127\.0\.0\.1)(:\d+)?$', o):
                self.send_header('Access-Control-Allow-Origin', o); self.send_header('Vary', 'Origin')
                self.send_header('Access-Control-Allow-Private-Network', 'true')
                self.send_header('Access-Control-Allow-Headers', 'X-Filename, X-Size, X-Offset, Content-Type, Last-Event-ID, Authorization'); self.send_header('Access-Control-Allow-Methods', 'GET, POST, PUT, OPTIONS')
        def _json(self, code, obj):
            b = json.dumps(obj, default=_np).encode(); self.send_response(code); self._cors(); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(b))); self.end_headers(); self.wfile.write(b)
        def do_OPTIONS(self): self.send_response(204); self._cors(); self.send_header('Content-Length', '0'); self.end_headers()
        def _auth(self):
            if not S.a.token: return True
            from urllib.parse import urlsplit, parse_qs
            q = parse_qs(urlsplit(self.path).query).get('token', [''])[0]
            ok = self.headers.get('Authorization', '') == 'Bearer ' + S.a.token or q == S.a.token
            if not ok: self._json(401, dict(error='bad or missing token'))
            return ok
        def _post_check(self, jid, query):
            """POST /jobs/<id>/checks: {doc: index of a PDF in the job (the 'docs' of the import), page, part?, bom_csv?, tol_mm?} as JSON, or the PDF itself as application/pdf with ?page=N[&part=K][&tol_mm=X][&name=FILE.pdf]"""
            j = S.jobs.get(jid)
            if not j: return self._json(404, dict(error='not found'))
            n = int(self.headers.get('Content-Length', 0)); ctype = self.headers.get('Content-Type', ''); bom = None
            try:
                if 'json' in ctype:
                    if n > 1 << 20: return self._json(413, dict(error='request too large'))
                    body = json.loads(self.rfile.read(n) or b'{}'); idx = body.get('doc'); page = int(body.get('page', 1)); part = body.get('part') or None; tol = float(body.get('tol_mm', 0.25)); bom = body.get('bom_csv')
                    if not isinstance(idx, int) or not 0 <= idx < len(j.doc_files): return self._json(400, dict(error='"doc" must be the index of a PDF in this job (0..%d)' % (len(j.doc_files) - 1)))
                    pdf = j.doc_files[idx]; name = os.path.basename(pdf)
                elif 'pdf' in ctype:
                    if n > 300 << 20: return self._json(413, dict(error='PDF too large (300 MB limit)'))
                    page = int(query.get('page', ['1'])[0]); part = query.get('part', [''])[0] or None; tol = float(query.get('tol_mm', ['0.25'])[0]); name = os.path.basename(query.get('name', [''])[0])[:120]; pdf = os.path.join(j.dir, 'check_upload_%s.pdf' % uuid.uuid4().hex[:8])
                    with open(pdf, 'wb') as f:
                        while n > 0:
                            b = self.rfile.read(min(n, 1 << 20))
                            if not b: break
                            f.write(b); n -= len(b)
                    if n > 0: os.remove(pdf); return self._json(400, dict(error='upload incomplete'))
                else: return self._json(415, dict(error='send JSON or application/pdf'))
            except (ValueError, TypeError): return self._json(400, dict(error='bad request body or parameters'))
            if not 1 <= page <= 10000 or not 0.05 <= tol <= 5 or (part is not None and not re.fullmatch(r'[\w.-]+', str(part))) or (bom is not None and (not isinstance(bom, str) or len(bom) > 200_000)): return self._json(400, dict(error='page must be 1..10000, tol_mm 0.05..5, part a part key, bom_csv a string under 200 kB'))
            name = re.sub(r'[^\w .()\-]', '_', name or '')[:120] or None
            try: c = S.start_check(j, pdf, page, part, bom, tol, name)
            except RuntimeError as e: return self._json(409, dict(error=str(e)))
            self._json(202, dict(check=c['id'], url=f'/jobs/{jid}/checks/{c["id"]}'))
        def do_POST(self):
            if not self._auth(): return
            query = parse_qs(urlsplit(self.path).query); self.path = self.path.split('?')[0]
            m = re.match(r'^/jobs/(\w+)/checks$', self.path)
            if m: return self._post_check(m.group(1), query)
            if self.path == '/jobs' and S.a.replay:
                n = int(self.headers.get('Content-Length', 0))
                while n > 0:    # the upload body is ignored in replay mode
                    b = self.rfile.read(min(n, 1 << 20)); n -= len(b)
                    if not b: break
                return self._json(200, dict(job=S.start_replay().id))
            if self.path == '/uploads':
                fn = os.path.basename(self.headers.get('X-Filename', 'upload.zip')); ext = os.path.splitext(fn)[1].lower()
                if ext not in ('.zip', '.sldprt', '.sldasm'): return self._json(400, dict(error='unsupported file type ' + ext))
                try: size = int(self.headers.get('X-Size', ''))
                except ValueError: return self._json(400, dict(error='X-Size required'))
                m = S.upload_new(fn, size); return self._json(200, dict(upload=m['id'], offset=0, chunk=32 << 20))
            m = re.match(r'^/uploads/(\w+)/complete$', self.path)
            if m:
                if not S._up(m.group(1)): return self._json(404, dict(error='unknown upload'))
                try: return self._json(200, dict(job=S.upload_done(m.group(1)).id))
                except ValueError as e: return self._json(409, dict(error=str(e), offset=S.upload_offset(m.group(1))))
            if self.path == '/jobs' and 'json' in self.headers.get('Content-Type', ''):
                n = int(self.headers.get('Content-Length', 0))
                try: body = json.loads(self.rfile.read(n) or b'{}')
                except ValueError: return self._json(400, dict(error='bad json'))
                if 'cached' in body:    # "do you already have this file?" (its identity, asmcache.py): yes starts the import, no is a 404 and the viewer uploads
                    ident = body.get('cached'); fn = os.path.basename(str(body.get('filename') or 'model.zip'))
                    if not S.ac or not valid_id(ident) or not S.ac.get(ident): return self._json(404, dict(error='not cached'))
                    return self._json(200, dict(job=S.start_cached(ident, fn).id, cached=True))
                url = body.get('url', '')
                if not S.a.token: return self._json(403, dict(error='import from URL needs --token (the helper must not fetch URLs for unauthenticated callers)'))
                bad = S.url_ok(url)
                if bad: return self._json(400, dict(error=bad))
                fn = os.path.basename(url.split('?')[0]) or 'download.zip'; ext = os.path.splitext(fn)[1].lower()
                if ext not in ('.zip', '.sldprt', '.sldasm'): return self._json(400, dict(error='unsupported file type ' + ext))
                return self._json(200, dict(job=S.start_url(url, fn).id))
            if self.path == '/jobs':
                fn = os.path.basename(self.headers.get('X-Filename', 'upload.zip')); ext = os.path.splitext(fn)[1].lower()
                if ext not in ('.zip', '.sldprt', '.sldasm'): return self._json(400, dict(error='unsupported file type ' + ext))
                n = int(self.headers.get('Content-Length', 0)); tmp = os.path.join(S.root, 'up_' + uuid.uuid4().hex)
                with open(tmp, 'wb') as f:
                    while n > 0:
                        b = self.rfile.read(min(n, 1 << 20))
                        if not b: break
                        f.write(b); n -= len(b)
                if n > 0: os.remove(tmp); return self._json(400, dict(error='upload incomplete'))
                return self._json(200, dict(job=S.start(fn, tmp).id))
            m = re.match(r'^/jobs/(\w+)/cancel$', self.path)
            if m and m.group(1) in S.jobs: S.stop(S.jobs[m.group(1)]); return self._json(200, dict(ok=True))
            m = re.match(r'^/jobs/(\w+)/select$', self.path)
            if m:
                j = S.jobs.get(m.group(1))
                if not j: return self._json(404, dict(error='not found'))
                n = int(self.headers.get('Content-Length', 0))
                try: body = json.loads(self.rfile.read(n) or b'{}')
                except ValueError: return self._json(400, dict(error='bad json'))
                return self._json(200, dict(ok=S.select(j, body)))
            m = re.match(r'^/jobs/(\w+)/keepalive$', self.path)
            if m:
                j = S.jobs.get(m.group(1))
                if not j: return self._json(404, dict(error='not found'))
                return self._json(200, dict(ok=S.keepalive(j)))
            self._json(404, dict(error='not found'))
        def do_PUT(self):
            if not self._auth(): return
            m = re.match(r'^/uploads/(\w+)$', self.path.split('?')[0]); meta = S._up(m.group(1)) if m else None
            if not meta: return self._json(404, dict(error='unknown upload'))
            have = S.upload_offset(meta['id']); off = int(self.headers.get('X-Offset', -1)); n = int(self.headers.get('Content-Length', 0))
            if off != have or have + n > meta['size']:    # the client resumes from the offset we report
                while n > 0:
                    b = self.rfile.read(min(n, 1 << 20)); n -= len(b)
                    if not b: break
                return self._json(409, dict(error='offset mismatch', offset=have))
            with open(os.path.join(S.updir, meta['id'] + '.part'), 'ab') as f:
                while n > 0:
                    b = self.rfile.read(min(n, 1 << 20))
                    if not b: break
                    f.write(b); n -= len(b)
            self._json(200, dict(offset=S.upload_offset(meta['id'])))
        def _get_check(self, jid, cid, fname):
            j = S.jobs.get(jid)
            if not j: return self._json(404, dict(error='not found'))
            if cid is None: return self._json(200, dict(checks=[S.check_status(j, c) for c in j.checks.values()]))
            c = j.checks.get(cid)
            if not c: return self._json(404, dict(error='not found'))
            if fname is None: return self._json(200, S.check_status(j, c))
            path = os.path.join(c['dir'], fname)
            if fname not in S.CHECK_FILES or c['state'] != 'done' or not os.path.exists(path): return self._json(404, dict(error='not ready'))
            ct = dict(glb='model/gltf-binary', md='text/markdown; charset=utf-8', json='application/json')[fname.rsplit('.', 1)[1]]
            sz = os.path.getsize(path); self.send_response(200); self._cors(); self.send_header('Content-Type', ct); self.send_header('Content-Length', str(sz)); self.end_headers()
            with open(path, 'rb') as f: shutil.copyfileobj(f, self.wfile)
        def do_GET(self):
            if self.path.split('?')[0] == '/health': return self._json(200, dict(ok=True, version=VERSION, auth=bool(S.a.token), replay=bool(S.a.replay), cache=bool(S.ac), workers='persistent' if S.pool else 'one-shot'))
            if not self._auth(): return
            self.path = self.path.split('?')[0]
            if self.path == '/jobs': return self._json(200, dict(jobs=S.job_list()))
            m = re.match(r'^/uploads/(\w+)$', self.path)
            if m:
                u = S._up(m.group(1))
                return self._json(200, dict(offset=S.upload_offset(u['id']), size=u['size'])) if u else self._json(404, dict(error='unknown upload'))
            m = re.match(r'^/jobs/(\w+)/checks(?:/(\w+)(?:/([\w.]+))?)?$', self.path)
            if m: return self._get_check(*m.groups())
            m = re.match(r'^/jobs/(\w+)/(events|assembly\.glb|parts/([\w.-]+)\.glb|docs/(\d+)\.pdf|sheets/(\d+)\.png|previews/(\d+)\.glb)$', self.path)
            j = S.jobs.get(m.group(1)) if m else None
            if not j: return self._json(404, dict(error='not found'))
            if m.group(4) is not None:    # a drawing PDF, addressed by index (see run()'s docs map) rather than by its own filename
                idx = int(m.group(4)); path = j.doc_files[idx] if 0 <= idx < len(j.doc_files) else None
                if not path or not os.path.exists(path): return self._json(404, dict(error='not found'))
                sz = os.path.getsize(path); self.send_response(200); self._cors(); self.send_header('Content-Type', 'application/pdf'); self.send_header('Content-Length', str(sz)); self.end_headers()
                with open(path, 'rb') as f: shutil.copyfileobj(f, self.wfile)
                return
            if m.group(5) is not None:    # a drawing sheet preview image, addressed by the idx the 'drawings' event gave
                idx = int(m.group(5)); path = j.sheet_files[idx] if 0 <= idx < len(j.sheet_files) else None
                if not path or not os.path.exists(path): return self._json(404, dict(error='not found'))
                sz = os.path.getsize(path); self.send_response(200); self._cors(); self.send_header('Content-Type', 'image/png'); self.send_header('Content-Length', str(sz)); self.send_header('Cache-Control', 'private, max-age=3600'); self.end_headers()
                with open(path, 'rb') as f: shutil.copyfileobj(f, self.wfile)
                return
            if m.group(6) is not None:    # a preview stage, addressed by the index its part_preview event gave
                idx = int(m.group(6)); path = j.preview_files[idx] if 0 <= idx < len(j.preview_files) else None
                if not path or not os.path.exists(path): return self._json(404, dict(error='not found'))
                sz = os.path.getsize(path); self.send_response(200); self._cors(); self.send_header('Content-Type', 'model/gltf-binary'); self.send_header('Content-Length', str(sz)); self.end_headers()
                with open(path, 'rb') as f: shutil.copyfileobj(f, self.wfile)
                return
            if m.group(2) == 'events':
                self.send_response(200); self._cors(); self.send_header('Content-Type', 'text/event-stream'); self.send_header('Cache-Control', 'no-cache'); self.send_header('Connection', 'close'); self.end_headers()
                i = int(self.headers.get('Last-Event-ID', -1)) + 1
                try:
                    while True:
                        with j.cv:
                            if i >= len(j.events) and not j.done: j.cv.wait(10)
                            batch = j.events[i:]; stop = j.done and i + len(batch) >= len(j.events)
                        if not batch: self.wfile.write(b': keep-alive\n\n'); self.wfile.flush()
                        for k, (ev, data) in enumerate(batch):
                            self.wfile.write(f'id: {i + k}\nevent: {ev}\ndata: {json.dumps(data, default=_np)}\n\n'.encode())
                        self.wfile.flush(); i += len(batch)
                        if stop: break
                except (BrokenPipeError, ConnectionResetError): pass
                self.close_connection = True; return
            path = S.assembly_glb(j) if m.group(2) == 'assembly.glb' else j.ready.get(m.group(3))
            if not path or not os.path.exists(path): return self._json(404, dict(error='not ready'))
            sz = os.path.getsize(path); self.send_response(200); self._cors(); self.send_header('Content-Type', 'model/gltf-binary'); self.send_header('Content-Length', str(sz)); self.end_headers()
            with open(path, 'rb') as f: shutil.copyfileobj(f, self.wfile)
    return H
def check_workers():
    """The conversion workers are separate interpreters (so a hung part can be killed). They must see the same packages as this process:
    pip install --user puts numpy in the per-user site-packages, which an isolated (-I) or -s interpreter does not search."""
    r = subprocess.run([sys.executable, '-E', '-c', 'import numpy, scipy'], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit('A conversion worker cannot import numpy/scipy with %s:\n%s\nInstall them for that interpreter: %s -m pip install numpy scipy' % (sys.executable, r.stderr.strip()[-300:], sys.executable))
def main():
    check_workers()
    ap = argparse.ArgumentParser(); ap.add_argument('--host', default=os.environ.get('SLD_HOST', '127.0.0.1'), help='address to bind. Default loopback only; a container sets 0.0.0.0 (then --token is required)'); ap.add_argument('--port', type=int, default=8765); ap.add_argument('--origin', action='append', default=['https://ronclemens.github.io'])
    ap.add_argument('--jobs', type=int, default=max(1, (os.cpu_count() or 2) - 1)); ap.add_argument('--timeout', type=int, default=600, help='per-part seconds; a part that times out is retried once with --retry-factor times this and half the parallelism')
    ap.add_argument('--retry-factor', type=float, default=2.0); ap.add_argument('--work', help='work dir (cache, jobs). Default: ~/.sldprt-re/work, so the conversion cache survives restarts')
    ap.add_argument('--select-timeout', type=float, default=1800, help='seconds to wait after \'plan\' for the viewer\'s POST /jobs/<id>/select before converting everything anyway (the viewer answers immediately for a small import, or once its selection modal is confirmed for a large one; default 30 minutes -- a real multi-thousand-row import can take a person a while to pick through, and this only costs an idle wait, not CPU, so it is deliberately generous)')
    ap.add_argument('--check-timeout', type=int, default=900, help='seconds a drawing check may run before it is stopped')
    ap.add_argument('--token', default=os.environ.get('SLD_TOKEN'), help='require this bearer token (header, or ?token= for EventSource)')
    ap.add_argument('--replay', metavar='JOBDIR', help='serve a recorded job dir (events.jsonl + parts/) instead of converting'); ap.add_argument('--speed', type=float, default=1.0)
    ap.add_argument('--allow-host', action='append', default=['github.com', 'githubusercontent.com'], help='hosts the helper may download from (import by URL); subdomains included')
    ap.add_argument('--public-url', help='the https URL of the tunnel to this helper; prints a ready-to-open ipb_viz link for the phone')
    ap.add_argument('--viewer', default='https://ronclemens.github.io/ipb_viz/')
    ap.add_argument('--no-cache', action='store_true', help='bypass the conversion caches for this run (parts and whole assemblies): nothing is read from them or written to them (the files stay; delete <work>/cache and <work>/asm to clear them)')
    ap.add_argument('--asm-cache-gb', type=float, default=20, help='size limit of the whole-assembly cache (<work>/asm: each imported file with its converted parts, so opening it again skips the upload and the conversion); least recently used entries go first; 0 turns it off')
    ap.add_argument('--order', choices=['mixed', 'small-first', 'big-first'], default='small-first', help='which parts the workers take first: small-first (default: the most parts soonest), mixed (a third of the workers start on the biggest parts; measured: same end, later middle, see docs/perf-helper.md), big-first')
    ap.add_argument('--no-preview', action='store_true', help='do not send points and faces of a big part while it converts (part_preview), only the finished part')
    ap.add_argument('--one-shot-workers', action='store_true', help='start a new Python process per part (the old way) instead of keeping --jobs conversion workers running')
    a = ap.parse_args(); a.origins = set(a.origin)
    if a.no_cache: os.environ['SLDPRT_NO_CACHE'] = '1'    # inherited by the conversion workers
    if a.token == 'auto': import secrets; a.token = secrets.token_urlsafe(18)
    if a.host not in ('127.0.0.1', 'localhost', '::1') and not a.token: raise SystemExit('--host %s exposes the helper beyond this machine: set --token (or SLD_TOKEN).' % a.host)
    S = Server(a)
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(S)); srv.daemon_threads = True
    print(f'sldprt-re helper {VERSION} on http://{a.host}:{a.port}  (work dir {S.root}, allowed origins {sorted(a.origins)})', flush=True)
    if a.public_url:
        if not a.token: print('warning: --public-url without --token: anyone with the URL can use this helper. Use --token auto.', flush=True)
        from urllib.parse import quote
        print('open on the phone: %s?sldhelper=%s%s' % (a.viewer, quote(a.public_url.rstrip('/'), safe=''), '&sldtoken=' + a.token if a.token else ''), flush=True)
    elif a.token: print('token: ' + a.token, flush=True)
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
if __name__ == '__main__': main()
