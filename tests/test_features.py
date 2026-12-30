"""usage: python3 tests/test_features.py   -- src/features.py on hand-made face lists (no SolidWorks file):
  a 2 mm panel with a rectangular opening turned 30 degrees, a 3.2 mm hole whose wall is two half cylinders, a 6 mm boss rising from it with a
  2.5 mm bore, and a fillet (a quarter cylinder: neither hole nor boss); a hex standoff (5 mm across flats, 10 mm long, 2.5 mm bore);
  a hex nut (too short) and a tube (too big) that are not standoffs."""
import math, os, sys
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src'))
import features

ok = fail = 0
def t(cond, msg):
    global ok, fail
    ok, fail = (ok + 1, fail) if cond else (ok, fail + 1)
    print(('PASS  ' if cond else 'FAIL  ') + msg)

mm = 1e-3
def circle(c, r, z, a0=0.0, a1=2 * math.pi, n=48):
    th = np.linspace(a0, a1, n, endpoint=(a1 - a0) < 2 * math.pi - 1e-9)
    return np.stack([c[0] + r * np.cos(th), c[1] + r * np.sin(th), np.full(n, z)], 1)
def rect(c, w, h, z, turn=0.0):
    ca, sa = math.cos(turn), math.sin(turn)
    return np.array([[c[0] + x * ca - y * sa, c[1] + x * sa + y * ca, z] for x, y in ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2))])
def cyl(id_, c, r, z0, z1, outward, a0=0.0, a1=2 * math.pi):
    lo, hi = circle(c, r, z0, a0, a1), circle(c, r, z1, a0, a1)
    loops = [lo, hi] if a1 - a0 >= 2 * math.pi - 1e-9 else [np.vstack([lo, hi[::-1]])]
    return dict(id=id_, kind='cylinder', point=[c[0], c[1], 0.0], axis=[0, 0, 1], x_axis=[1, 0, 0], radius=r, outward=outward, loops=loops)

# the panel: its front face at z = 0 (outward +z), its back at z = -2 mm
OP, HOLE, BOSS = (20 * mm, 20 * mm), (50 * mm, 30 * mm), (70 * mm, 30 * mm)
front = dict(id=1, kind='plane', normal=[0, 0, 1], outward=1,
             loops=[rect((50 * mm, 30 * mm), 100 * mm, 60 * mm, 0), rect(OP, 10 * mm, 5 * mm, 0, math.radians(30)), circle(HOLE, 1.6 * mm, 0), circle(BOSS, 3 * mm, 0)],
             nbr=[[], [3], [4, 5], [6]])
back = dict(id=2, kind='plane', normal=[0, 0, 1], outward=-1,
            loops=[rect((50 * mm, 30 * mm), 100 * mm, 60 * mm, -2 * mm), rect(OP, 10 * mm, 5 * mm, -2 * mm, math.radians(30)), circle(HOLE, 1.6 * mm, -2 * mm)], nbr=[[], [3], [4, 5]])
wall = dict(id=3, kind='plane', normal=[1, 0, 0], outward=1, loops=[np.array([[0, 0, 0], [0, 0, -2 * mm], [1 * mm, 0, -2 * mm]]) + [OP[0], OP[1], 0]])
h1, h2 = cyl(4, HOLE, 1.6 * mm, -2 * mm, 0, -1, 0, math.pi), cyl(5, HOLE, 1.6 * mm, -2 * mm, 0, -1, math.pi, 2 * math.pi)
boss, bore = cyl(6, BOSS, 3 * mm, 0, 5 * mm, 1), cyl(7, BOSS, 1.25 * mm, 0, 5 * mm, -1)
top = dict(id=8, kind='plane', normal=[0, 0, 1], outward=1, loops=[circle(BOSS, 3 * mm, 5 * mm), circle(BOSS, 1.25 * mm, 5 * mm)], nbr=[[6], [7]])
fillet = cyl(9, (90 * mm, 50 * mm), 1 * mm, -2 * mm, 0, 1, 0, math.pi / 2)
P = features.extract([front, back, wall, h1, h2, boss, bore, top, fillet])

H = sorted(P['holes'], key=lambda h: h['d'])
t(len(H) == 2 and abs(H[1]['d'] - 3.2 * mm) < 1e-9 and abs(H[1]['depth'] - 2 * mm) < 1e-9, f"the 3.2 mm hole, its two half cylinders one hole, 2 mm deep; the boss's 2.5 mm bore: {[(h['d'], h['depth']) for h in H]}")
t(abs(H[1]['at'][0] - HOLE[0]) < 1e-9 and abs(abs(H[1]['axis'][2]) - 1) < 1e-9, f"... on its axis: {H[1]['at']}, {H[1]['axis']}")
t(len(P['bosses']) == 1 and abs(P['bosses'][0]['d'] - 6 * mm) < 1e-9 and abs(P['bosses'][0]['hole'] - 2.5 * mm) < 1e-9 and abs(P['bosses'][0]['length'] - 5 * mm) < 1e-9,
  f"the boss: 6 mm, 5 mm tall, a 2.5 mm hole on its axis (the fillet is neither): {P['bosses']}")
C = {c['shape']: c for c in P['cutouts'] if c['thickness']}
r = C.get('rect')
t(r and abs(r['w'] - 10 * mm) < 1e-6 and abs(r['h'] - 5 * mm) < 1e-6 and abs(r['thickness'] - 2 * mm) < 1e-9, f"the rectangular opening: 10 x 5 mm through a 2 mm wall, one record for its two faces: {r and (r['w'], r['h'], r['thickness'])}")
t(r and abs(abs(r['u_axis'][0]) - math.cos(math.radians(30))) < 1e-3 and abs(r['at'][0] - OP[0]) < 1e-9 and abs(r['at'][1] - OP[1]) < 1e-9,
  f"... its long side along the turn it is cut at, centred where it is: {r and (r['u_axis'], r['at'])}")
c = C.get('round')
t(c and abs(c['w'] - 3.2 * mm) < 0.05 * mm and abs(c['thickness'] - 2 * mm) < 1e-9, f"the round hole as an opening in the panel too: {c and (c['w'], c['thickness'])}")
t(not any(abs(x['w'] - 6 * mm) < 0.1 * mm for x in P['cutouts']), "where the boss stands on the face is not an opening")
t(all(len(x['outline']) <= features.MAX_OUTLINE for x in P['cutouts']), "outlines are kept short")
t(P['standoff'] is None, "a panel is not a standoff")

# a hex standoff: 5 mm across flats, 10 mm long, a 2.5 mm bore through it
def hexagon(af, z):
    R = af / 2 / math.cos(math.pi / 6); return np.array([[R * math.cos(math.pi / 6 + k * math.pi / 3), R * math.sin(math.pi / 6 + k * math.pi / 3), z] for k in range(6)])
def hex_part(af, length, bore_d):
    lo, hi = hexagon(af, 0), hexagon(af, length)
    sides = [dict(id=10 + k, kind='plane', normal=list(np.cross(lo[(k + 1) % 6] - lo[k], [0, 0, 1]) / np.linalg.norm(lo[(k + 1) % 6] - lo[k])), outward=1,
                  loops=[np.array([lo[k], lo[(k + 1) % 6], hi[(k + 1) % 6], hi[k]])]) for k in range(6)]
    ends = [dict(id=20, kind='plane', normal=[0, 0, 1], outward=-1, loops=[lo, circle((0, 0), bore_d / 2, 0)], nbr=[[], [30]]),
            dict(id=21, kind='plane', normal=[0, 0, 1], outward=1, loops=[hi, circle((0, 0), bore_d / 2, length)], nbr=[[], [30]])]
    return sides + ends + [cyl(30, (0, 0), bore_d / 2, 0, length, -1)]
S = features.extract(hex_part(5 * mm, 10 * mm, 2.5 * mm))['standoff']
t(S and S['section'] == 'hex' and abs(S['length'] - 10 * mm) < 1e-9 and abs(S['hole'] - 2.5 * mm) < 1e-9 and abs(S['od'] - 5 * mm / math.cos(math.pi / 6)) < 1e-6,
  f"the hex standoff: hex, 10 mm long, 2.5 mm bore, od across its corners: {S}")
t(S and sorted(round(e[2] / mm, 6) for e in S['ends']) == [0, 10], f"... its two end points on the axis: {S and S['ends']}")
t(features.extract(hex_part(5.5 * mm, 2.4 * mm, 2.5 * mm))['standoff'] is None, "a hex nut (2.4 mm long) is not a standoff")
tube = [cyl(40, (0, 0), 10 * mm, 0, 100 * mm, 1), cyl(41, (0, 0), 9 * mm, 0, 100 * mm, -1)]
t(features.extract(tube)['standoff'] is None, "a 20 mm tube, 100 mm long, is not a standoff")
t(features.extract([cyl(50, (0, 0), 1.5 * mm, 0, 8 * mm, 1)])['standoff'] is not None, "a plain round spacer (a bare cylinder) is one, section round")
print(f"\n{ok} passed, {fail} failed")
sys.exit(1 if fail else 0)
