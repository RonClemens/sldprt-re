"""Mechanical features of one part, for placing a circuit board in its enclosure (ipb_viz docs/drawing-frame.md, slice 3.2).

  part_features(path, schema) -> dict     (cached in $SLDPRT_CACHE by file hash; also: python3 features.py PART.SLDPRT SCHEMA  prints it as JSON)
  extract(faces) -> dict                  the same from a plain face list (what the tests drive)

All in the part's own frame and metres, the frame its GLB and its instance matrices use (row vectors: world = p @ M[:3,:3] + M[3,:3]).

  holes     [{ at, axis, d, depth, span: [v0, v1] }]       concave cylinders (material outside them) covering most of a turn, coaxial pieces of one
                                                            radius merged: a drilled or tapped hole, a standoff's bore. `at` is the axis point at v0,
                                                            `span` its extent along `axis` from the cylinder's own origin projection.
  bosses    [{ at, axis, d, length, span, hole }]          convex cylinders the same way: a moulded boss, a standoff's body, a stud; `hole` the
                                                            diameter of a hole on the same axis (a boss for a screw), else null.
  cutouts   [{ at, normal, shape, w, h, area, outline, thickness }]
                                                            a planar face's inner loops whose walls go in behind it: the openings in a panel (a
                                                            loop where a boss or a rib rises from the face is not one). shape "round" | "rect" | "other";
                                                            w >= h the opening's size along its own long and short axes; outline the loop in the face's
                                                            plane ([[u, v], ...] about `at`, along `u_axis` / `v_axis`); thickness the wall's, when the
                                                            same opening is found on a parallel face behind it (one record for the two), else null.
  standoff  { at, axis, length, od, hole, ends: [p0, p1], section: "round" | "hex" | "square" | "other" } | null
                                                            the whole part is a standoff (or spacer, stud): every full cylinder on one axis, the body
                                                            a prism on that axis (its planes along or square to it; od across a hex's corners), longer than it is thin, and of a
                                                            standoff's size (at most 15 mm across and 60 mm long: a tube or a shaft is not one). ends are
                                                            the axis points at its two end faces; which one carries the board is the placement's call.
"""
import hashlib, json, math, os, sys
import numpy as np

FULL_TURN = math.radians(300)        # a cylinder covering less than this is a fillet or a slot end, not a hole or a boss
AXIS_TOL = 2e-5                      # m: two cylinder pieces on one axis (20 um)
ANG_TOL = 1e-3                       # rad
STANDOFF_MAX_OD, STANDOFF_MAX_LEN = 0.015, 0.060   # m: board standoffs and spacers (M2 to M5 hex or round, up to 60 mm)
MAX_OUTLINE = 96                     # points kept per cutout outline


def _u(v):
    v = np.asarray(v, float); n = np.linalg.norm(v); return v / n if n > 0 else v


def _coverage(angles):
    """How much of a turn a set of angles spans: a full turn less the widest gap between them."""
    a = np.sort(np.mod(np.asarray(angles, float), 2 * math.pi))
    if len(a) < 2: return 0.0
    gaps = np.diff(np.concatenate([a, [a[0] + 2 * math.pi]]))
    return 2 * math.pi - float(gaps.max())


def _same_axis(a, b):
    if abs(abs(a['axis'] @ b['axis']) - 1) > ANG_TOL: return False
    d = b['p'] - a['p']; return np.linalg.norm(d - (d @ a['axis']) * a['axis']) < AXIS_TOL


def _cylinders(faces, concave):
    """Cylinder faces of one kind, coaxial pieces of one radius merged: [{p, axis, r, v0, v1, cover}]."""
    out = []
    for f in faces:
        if f['kind'] != 'cylinder' or (f['outward'] < 0) != concave: continue
        ax = _u(f['axis']); p = np.asarray(f['point'], float); x = _u(f['x_axis']); y = np.cross(ax, x)
        pts = np.vstack(f['loops']) if f['loops'] else np.zeros((0, 3))
        if not len(pts): continue
        d = pts - p; v = d @ ax; ang = np.arctan2(d @ y, d @ x)
        c = dict(p=p, axis=ax, x=x, y=y, r=float(f['radius']), v0=float(v.min()), v1=float(v.max()), ang=list(ang))
        for o in out:
            if abs(o['r'] - c['r']) < AXIS_TOL and _same_axis(o, c):
                dv = (c['p'] - o['p']) @ o['axis']; s = 1.0 if c['axis'] @ o['axis'] > 0 else -1.0
                lo, hi = sorted((dv + s * c['v0'], dv + s * c['v1']))
                o['v0'], o['v1'] = min(o['v0'], lo), max(o['v1'], hi)
                dd = pts - o['p']; o['ang'] += list(np.arctan2(dd @ o['y'], dd @ o['x'])); break
        else: out.append(c)
    for c in out: c['cover'] = _coverage(c.pop('ang'))
    return [c for c in out if c['cover'] >= FULL_TURN]


def _r(v, n=6): return [round(float(x), n) + 0.0 for x in v] if hasattr(v, '__len__') else round(float(v), n) + 0.0


def _plane_frame(n):
    n = _u(n); a = np.array([1.0, 0, 0]) if abs(n[0]) < 0.9 else np.array([0, 1.0, 0])
    u = _u(np.cross(a, n)); return u, np.cross(n, u)


def _area(P):
    x, y = P[:, 0], P[:, 1]; return 0.5 * float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def _opening(P3, n):
    """One inner loop as an opening: its centre, its own long / short axes and size, area, shape, outline."""
    u, v = _plane_frame(n); c0 = P3.mean(0); Q = np.stack([(P3 - c0) @ u, (P3 - c0) @ v], 1)
    A = abs(_area(Q)); per = float(np.linalg.norm(np.diff(np.vstack([Q, Q[:1]]), axis=0), axis=1).sum())
    # its own axes: the turn (in 1 degree steps over a half turn) with the smallest box
    best = None
    for k in range(90):
        t = math.radians(k); R = np.array([[math.cos(t), math.sin(t)], [-math.sin(t), math.cos(t)]]); S = Q @ R.T
        w, h = S.max(0) - S.min(0)
        if best is None or w * h < best[0] - 1e-18: best = (w * h, t, S)
    _, t, S = best
    mid = (S.max(0) + S.min(0)) / 2; w, h = S.max(0) - S.min(0)
    ua = math.cos(t) * u + math.sin(t) * v; va = np.cross(_u(n), ua)
    centre = c0 + mid[0] * ua + mid[1] * va; S = S - mid                         # the middle of its box, not the mean of its points
    if h > w: w, h, ua, va, S = h, w, va, -ua, np.stack([S[:, 1], -S[:, 0]], 1)   # u along the long side
    circ = 4 * math.pi * A / per ** 2 if per > 0 else 0
    shape = 'round' if circ > 0.97 and h / max(w, 1e-12) > 0.97 else 'rect' if A / max(w * h, 1e-18) > 0.9 else 'other'
    step = max(1, int(math.ceil(len(S) / MAX_OUTLINE)))
    return dict(at=centre, normal=_u(n), u_axis=ua, v_axis=va, shape=shape, w=float(w), h=float(h), area=float(A), outline=S[::step])


def _rises(f, i, byid):
    """Whether the faces around inner loop i of plane face f rise in front of it (a boss or a rib standing on the face, not an opening in it).
    Without neighbours (a hand-made face list) it is an opening."""
    nb = (f.get('nbr') or [[]] * len(f['loops']))[i]
    n = _u(f['normal']) * (1 if f['outward'] > 0 else -1); o = np.asarray(f['loops'][i][0], float)
    d = [float((q - o) @ n) for j in nb if j in byid and byid[j] is not f for L in byid[j]['loops'] for q in L]
    d = [x for x in d if abs(x) > AXIS_TOL]
    return bool(d) and sum(d) > 0


def _cutouts(faces):
    ops = []; byid = {f['id']: f for f in faces if 'id' in f}
    for f in faces:
        if f['kind'] != 'plane' or len(f['loops']) < 2: continue
        n = _u(f['normal']) * (1 if f['outward'] > 0 else -1); u, v = _plane_frame(n); o = np.asarray(f['loops'][0][0], float)
        areas = [abs(_area(np.stack([(L - o) @ u, (L - o) @ v], 1))) for L in map(np.asarray, f['loops'])]
        outer = int(np.argmax(areas))
        for i, L in enumerate(f['loops']):
            if i != outer and len(L) >= 3 and not _rises(f, i, byid): ops.append(_opening(np.asarray(L, float), n))
    # the same opening on the wall's other face: one record, with the wall's thickness
    out, used = [], set()
    for i, a in enumerate(ops):
        if i in used: continue
        a = dict(a, thickness=None)
        for j in range(i + 1, len(ops)):
            b = ops[j]
            if j in used or a['normal'] @ b['normal'] > -1 + ANG_TOL: continue
            d = b['at'] - a['at']; t = abs(d @ a['normal'])
            lateral = np.linalg.norm(d - (d @ a['normal']) * a['normal'])
            if lateral < max(1e-4, 0.02 * a['w']) and abs(b['w'] - a['w']) < max(1e-4, 0.02 * a['w']) and abs(b['h'] - a['h']) < max(1e-4, 0.02 * a['w']) and t > 0:
                a['thickness'] = float(t); used.add(j); break
        out.append(a)
    return out


def _standoff(faces, holes, bosses):
    """The whole part as a standoff: its full cylinders on one axis, its planes along or square to that axis (a hex's or a square's sides,
    its end faces), its body within a standoff's size and longer than it is thin."""
    full = holes + bosses
    if not full: return None
    ref = max(full, key=lambda c: c['v1'] - c['v0'])
    if any(not _same_axis(ref, c) for c in full): return None
    sides = []
    for f in faces:
        if f['kind'] != 'plane': continue
        c = abs(_u(f['normal']) @ ref['axis'])
        if c > 1 - ANG_TOL: continue                                                  # an end face
        if c > ANG_TOL: return None                                                   # a face at a slant to the axis: not a prism
        sides.append(f)
    pts = np.vstack([np.asarray(L, float) for f in faces for L in f['loops'] if len(L)])
    d = pts - ref['p']; v = d @ ref['axis']; rad = np.linalg.norm(d - np.outer(v, ref['axis']), axis=1)
    length = float(v.max() - v.min()); body = 2 * float(rad.max())
    if length < 0.6 * body: return None                                               # a washer or a nut
    if body > STANDOFF_MAX_OD or length > STANDOFF_MAX_LEN: return None               # a tube, a shaft, a rod: the shape, not the size, of a standoff
    hole = 2 * max((h['r'] for h in holes), default=0.0) or None
    ends = [ref['p'] + v.min() * ref['axis'], ref['p'] + v.max() * ref['axis']]
    canon = lambda n: tuple(np.round(n if next((x for x in n if abs(x) > 1e-6), 1) > 0 else -n, 3) + 0.0)   # a side and its opposite one direction
    dirs = {canon(_u(f['normal'])) for f in sides}
    return dict(at=_r(ends[0]), axis=_r(ref['axis']), length=_r(length), od=_r(body), hole=_r(hole) if hole else None, ends=[_r(e) for e in ends],
                section='round' if not sides else 'hex' if len(dirs) == 3 else 'square' if len(dirs) == 2 else 'other')


def extract(faces):
    """faces: [{ kind: "plane" | "cylinder" | other, outward: +1 | -1 (the face's outward normal is the surface's normal times this),
    plane: normal; cylinder: point, axis, x_axis, radius; loops: [[x, y, z], ...] per loop }] -> the features (module docstring)."""
    for f in faces: f['loops'] = [np.asarray(L, float) for L in f.get('loops', [])]
    holes, bosses = _cylinders(faces, True), _cylinders(faces, False)
    H = [dict(at=_r(h['p'] + h['v0'] * h['axis']), axis=_r(h['axis']), d=_r(2 * h['r']), depth=_r(h['v1'] - h['v0']), span=_r([h['v0'], h['v1']])) for h in holes]
    B = []
    for b in bosses:
        bore = [h for h in holes if _same_axis(b, h) and h['r'] < b['r']]
        B.append(dict(at=_r(b['p'] + b['v0'] * b['axis']), axis=_r(b['axis']), d=_r(2 * b['r']), length=_r(b['v1'] - b['v0']), span=_r([b['v0'], b['v1']]),
                      hole=_r(2 * max(h['r'] for h in bore)) if bore else None))
    C = [dict(at=_r(c['at']), normal=_r(c['normal']), u_axis=_r(c['u_axis']), v_axis=_r(c['v_axis']), shape=c['shape'], w=_r(c['w']), h=_r(c['h']),
              area=_r(c['area'], 10), outline=[_r(q) for q in c['outline']], thickness=_r(c['thickness']) if c['thickness'] else None) for c in _cutouts(faces)]
    return dict(units='m', holes=H, bosses=B, cutouts=C, standoff=_standoff(faces, holes, bosses))


def faces_of(br):
    """A decoded body (brep.Brep) as extract()'s face list. A face whose loops cannot be built is left out (it adds nothing to find)."""
    N = br.N; out = []
    for f in N.values():
        if f['name'] != 'FACE': continue
        s = N[f['surface']]; sg = (1 if f['sense'] == '+' else -1) * (1 if s.get('sense', '+') == '+' else -1)
        if s['name'] == 'PLANE': g = dict(kind='plane', normal=s['normal'])
        elif s['name'] == 'CYLINDER': g = dict(kind='cylinder', point=s['pvec'], axis=s['axis'], x_axis=s['x_axis'], radius=s['radius'])
        else: g = dict(kind=s['name'].lower())
        try: g['loops'] = br.face_loops_directed(f['id'])
        except Exception: continue
        nbr, l = [], f['loop']                                                        # per loop, the faces across its edges
        while l != 1:
            h = h0 = N[l]['halfedge']; ids = set()
            while True:
                o = N[h].get('other', 1)
                if o != 1 and N[o].get('loop', 1) != 1: ids.add(N[N[o]['loop']]['face'])
                h = N[h]['forward']
                if h == h0: break
            nbr.append(sorted(ids)); l = N[l]['next']
        g.update(outward=sg, id=f['id'], nbr=nbr); out.append(g)
    return out


def part_features(path, schema):
    """The features of one SLDPRT (its largest body), cached by file hash beside the mesh cache."""
    cache = os.environ.get('SLDPRT_CACHE'); key = None
    if cache:
        key = os.path.join(cache, 'features-' + hashlib.sha256(open(path, 'rb').read()).hexdigest()[:32] + '.json')
        if os.path.exists(key):
            try: return json.load(open(key))
            except Exception: pass
    from sldcont import read_streams
    from sldprt2glb import geometry_transmits
    from brep import Brep
    best = None
    for _, _, raw in geometry_transmits(read_streams(path)):
        if b'TRANSMIT FILE (deltas)' in raw[:80]: continue
        try: br = Brep(raw, schema)
        except Exception: continue
        nf = sum(1 for n in br.N.values() if n['name'] == 'FACE')
        if nf and (best is None or nf > best[0]): best = (nf, br)
    if best is None: return None
    r = extract(faces_of(best[1]))
    if key:
        os.makedirs(cache, exist_ok=True); tmp = key + '.%d.tmp' % os.getpid(); json.dump(r, open(tmp, 'w')); os.replace(tmp, key)
    return r


if __name__ == '__main__':
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    json.dump(part_features(sys.argv[1], sys.argv[2]), sys.stdout, indent=1)
