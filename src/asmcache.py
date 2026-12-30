"""Whole-assembly cache for serve.py (docs/perf-helper.md).

The per-part cache (sldprt2glb.py) saves the tessellation, but a second open of the same model still re-uploaded it,
re-extracted it, re-planned it, wrote every part GLB again, re-read every part's features and re-solved the mates.
This keeps, per uploaded file, everything an import produced: the source file itself, the events the viewer needs
(plan, drawings, properties, mates), and each part's GLB and features. A second open replays those at once and only
converts the parts the first open did not (a part left out of the first selection).

Identity of an upload (zip_identity): for a ZIP, SHA-256 over its size and its central directory to the end of the file.
The central directory lists every member's CRC-32, sizes and times, so any change to any member changes it; the
viewer computes the same identity from the tail of the file before uploading, so a second open skips the upload too.
Other files: SHA-256 of the whole file (they are single parts or assemblies, small).
An entry is also keyed to the converter (CONVERTER below): a converter change makes every entry a miss.
Everything stays in the helper's own work dir on the user's machine; nothing here ever leaves it."""
import hashlib, json, os, shutil, struct, threading, time
ID_PREFIX = b'ipb-zipid/1\n'
ASM_CACHE_VERSION = '1'


def converter_key():
    from sldprt2glb import CACHE_VERSION, SELECT_RULE
    from brep import TOL
    return '%s|%s|%r|%s' % (CACHE_VERSION, SELECT_RULE, TOL, ASM_CACHE_VERSION)


def zip_identity(path, max_cd=64 << 20):
    """'z1-<sha256 hex>' for a ZIP (see module doc), None when it is not a readable ZIP"""
    size = os.path.getsize(path)
    if size < 22: return None
    with open(path, 'rb') as f:
        n = min(size, 65557); f.seek(size - n); tail = f.read(n)
        e = tail.rfind(b'PK\x05\x06')
        if e < 0: return None
        cd_off = struct.unpack_from('<I', tail, e + 16)[0]
        if cd_off == 0xFFFFFFFF:                          # ZIP64: the locator just before the end record points at the ZIP64 end record
            if e < 20 or tail[e - 20:e - 16] != b'PK\x06\x07': return None
            z64 = struct.unpack_from('<Q', tail, e - 12)[0]; f.seek(z64); r = f.read(56)
            if r[:4] != b'PK\x06\x06': return None
            cd_off = struct.unpack_from('<Q', r, 48)[0]
        if cd_off >= size or size - cd_off > max_cd: return None
        f.seek(cd_off)
        if f.read(4) not in (b'PK\x01\x02', b'PK\x05\x06', b'PK\x06\x06'): return None    # an empty ZIP's directory is its end record
        f.seek(cd_off); h = hashlib.sha256(ID_PREFIX + str(size).encode() + b'\n')
        while True:
            b = f.read(1 << 20)
            if not b: break
            h.update(b)
    return 'z1-' + h.hexdigest()


def file_identity(path):
    if path.lower().endswith('.zip'):
        z = zip_identity(path)
        if z: return z
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''): h.update(b)
    return 'f1-' + h.hexdigest()


def valid_id(i): return isinstance(i, str) and len(i) == 67 and i[:3] in ('z1-', 'f1-') and all(c in '0123456789abcdef' for c in i[3:])


class AsmCache:
    """<work>/asm/<identity>/: source<ext>, meta.json, parts/<key>.glb[.features.json], docs/<n>.pdf, sheets/<n>.png"""
    def __init__(s, root, max_bytes):
        s.root = root; s.max = max_bytes; os.makedirs(root, exist_ok=True); s.lock = threading.Lock(); s.conv = converter_key()

    def dir(s, ident): return os.path.join(s.root, ident)

    def get(s, ident):
        """the entry's meta when it is complete enough to replay (plan recorded, same converter, source kept), else None"""
        if not valid_id(ident): return None
        try: m = json.load(open(os.path.join(s.dir(ident), 'meta.json')))
        except (OSError, ValueError): return None
        if m.get('converter') != s.conv or not m.get('plan') or not os.path.exists(os.path.join(s.dir(ident), m.get('source', '-'))): return None
        m['used'] = time.time(); s._write(ident, m); return m

    def source(s, ident, m): return os.path.join(s.dir(ident), m['source'])

    def _write(s, ident, m):
        d = s.dir(ident); os.makedirs(d, exist_ok=True); t = os.path.join(d, 'meta.json.tmp')
        with open(t, 'w') as f: json.dump(m, f)
        os.replace(t, os.path.join(d, 'meta.json'))

    def begin(s, ident, filename, upload_path):
        """a new entry: keeps the upload as its source (a move, not a copy). Returns the entry dir."""
        d = s.dir(ident)
        with s.lock:
            shutil.rmtree(d, ignore_errors=True); os.makedirs(os.path.join(d, 'parts')); src = 'source' + os.path.splitext(filename)[1].lower()
            shutil.move(upload_path, os.path.join(d, src))
            s._write(ident, dict(id=ident, filename=filename, source=src, converter=s.conv, created=time.time(), used=time.time(), plan=None, parts={}, paths={}))
        return d

    def update(s, ident, fn):
        """read-modify-write the entry's meta under the lock: fn(meta) changes it in place"""
        with s.lock:
            try: m = json.load(open(os.path.join(s.dir(ident), 'meta.json')))
            except (OSError, ValueError): return None
            fn(m); s._write(ident, m); return m

    def drop(s, ident):
        with s.lock: shutil.rmtree(s.dir(ident), ignore_errors=True)

    def size(s, ident):
        n = 0
        for dp, _, fs in os.walk(s.dir(ident)):
            for f in fs:
                try: n += os.path.getsize(os.path.join(dp, f))
                except OSError: pass
        return n

    def evict(s, keep=()):
        """least recently used entries go until the cache is under its size limit (the ones in `keep` stay)"""
        with s.lock:
            ents = []
            for e in os.listdir(s.root):
                if not valid_id(e): continue
                try: used = json.load(open(os.path.join(s.dir(e), 'meta.json'))).get('used', 0)
                except (OSError, ValueError): used = 0
                ents.append((used, e, s.size(e)))
            total = sum(x[2] for x in ents)
            for used, e, n in sorted(ents):
                if total <= s.max: break
                if e in keep: continue
                shutil.rmtree(s.dir(e), ignore_errors=True); total -= n
