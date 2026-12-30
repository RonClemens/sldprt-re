"""Progressive detail for a big part while it converts (docs/perf-helper.md, "Progressive detail"): points, then faces,
then the solid.

A part's B-rep is decoded in a fraction of a second; nearly all of a big part's time is meshing its curved faces one
by one. So while a part converts, the worker can show what it already has:
  points  every edge of the chosen bodies sampled as points (the part's outline as a dot cloud), sent once the part
          has taken PREVIEW_AFTER seconds (the edge polylines are the ones the mesher needs anyway: no extra work)
  faces   the faces meshed so far, as one mesh, at most every FACES_EVERY seconds after that
  solid   the finished part (part_done), as before
A part that finishes within PREVIEW_AFTER seconds sends nothing extra, so small parts cost nothing.
Each stage is a small GLB next to the part's output (<out>.pv<n>.glb, in part coordinates like the part itself)."""
import os, struct, json, threading, time
import numpy as np
PREVIEW_AFTER = float(os.environ.get('SLD_PREVIEW_AFTER', '1.0'))
FACES_EVERY = float(os.environ.get('SLD_PREVIEW_EVERY', '2.0'))
MAX_POINTS = 30000
COST_RATIO = float(os.environ.get('SLD_PREVIEW_COST_RATIO', '30'))   # see Previewer.__call__


def write_points_glb(path, P, name='preview'):
    """a glTF POINTS primitive (mode 0): GLTFLoader makes it a THREE.Points"""
    P = np.asarray(P, '<f4').reshape(-1, 3); pb = P.tobytes()
    js = {"asset": {"version": "2.0", "generator": "sldprt-re preview"}, "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0, "name": name}],
          "meshes": [{"name": name, "primitives": [{"attributes": {"POSITION": 0}, "mode": 0}]}],
          "accessors": [{"bufferView": 0, "componentType": 5126, "count": len(P), "type": "VEC3", "min": P.min(0).tolist(), "max": P.max(0).tolist()}],
          "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pb), "target": 34962}], "buffers": [{"byteLength": len(pb)}]}
    j = json.dumps(js, separators=(',', ':')).encode(); j += b' ' * ((4 - len(j) % 4) % 4); blob = pb + b'\0' * ((4 - len(pb) % 4) % 4)
    with open(path, 'wb') as fh:
        fh.write(struct.pack('<4sII', b'glTF', 2, 12 + 8 + len(j) + 8 + len(blob)))
        fh.write(struct.pack('<I4s', len(j), b'JSON') + j); fh.write(struct.pack('<I4s', len(blob), b'BIN\0') + blob)


def vertex_normals(P, I):
    """area-weighted vertex normals (the preview's faces are not oriented yet: the viewer draws them double-sided)"""
    n = np.zeros_like(P)
    f = np.cross(P[I[:, 1]] - P[I[:, 0]], P[I[:, 2]] - P[I[:, 0]])
    for k in range(3): np.add.at(n, I[:, k], f)
    L = np.linalg.norm(n, axis=1, keepdims=True); return n / np.maximum(L, 1e-30)


def edge_points(bodies):
    pts = []
    for c in bodies:
        br = c['br']
        for eid, e in br.N.items():
            if e.get('name') != 'EDGE': continue
            try: p = br.edge_poly(eid)
            except Exception: continue
            if p is not None and len(p): pts.append(np.asarray(p, float).reshape(-1, 3))
    if not pts: return None
    P = np.vstack(pts)
    if len(P) > MAX_POINTS: P = P[np.linspace(0, len(P) - 1, MAX_POINTS).astype(int)]
    return P


class Previewer:
    """the hook sldprt2glb calls while converting one part; emit(dict) sends a stage to whoever runs the worker"""
    def __init__(s, out, emit):
        s.out = out; s.emit = emit; s.t0 = time.time(); s.lock = threading.Lock(); s.closed = False; s.n = 0
        s.points = None; s.sent_points = False; s.faces = []; s.faces_total = 0; s.last = 0.0; s.timer = None; s.gap = FACES_EVERY

    def __call__(s, what, data):
        try:
            if what == 'bodies':
                s.faces_total = sum(sum(1 for f in c['br'].N.values() if f.get('name') == 'FACE') for c in data)
                s.points = edge_points(data)
                s.timer = threading.Timer(max(0.0, PREVIEW_AFTER - (time.time() - s.t0)), s.send_points); s.timer.daemon = True; s.timer.start()
            elif what == 'face':
                s.faces.append((data['X'], data['t']))
                now = time.time()
                if now - s.t0 >= PREVIEW_AFTER:
                    s.send_points()
                    if now - s.last >= s.gap:
                        s.send_faces(); s.last = time.time()
                        # each faces stage re-writes every face so far, on the converting thread: wait at least COST_RATIO times as long as that
                        # took before the next, so the previews cost the part a few per cent at most (a 2M-triangle part lost 17% without this)
                        s.gap = max(FACES_EVERY, COST_RATIO * (s.last - now))
        except Exception: pass                                  # a preview must never fail a part

    def _file(s):
        s.n += 1; return '%s.pv%d.glb' % (s.out, s.n)

    def send_points(s):
        with s.lock:
            if s.closed or s.sent_points or s.points is None: return
            s.sent_points = True; f = s._file(); write_points_glb(f, s.points)
            s.emit(dict(stage='points', file=f, points=len(s.points), faces_total=s.faces_total))

    def send_faces(s):
        with s.lock:
            if s.closed or not s.faces: return
            Ps, Is, off = [], [], 0
            for X, t in s.faces: Ps.append(X); Is.append(np.asarray(t, int).reshape(-1, 3) + off); off += len(X)
            P = np.vstack(Ps); I = np.vstack(Is); f = s._file()
            from export import write_glb
            write_glb(f, P, vertex_normals(P, I), I, (0.62, 0.66, 0.72), 'preview')
            s.emit(dict(stage='faces', file=f, faces_done=len(s.faces), faces_total=s.faces_total, triangles=len(I)))

    def close(s):
        with s.lock:
            s.closed = True
            if s.timer: s.timer.cancel()
