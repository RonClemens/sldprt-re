#!/usr/bin/env python3
"""Which bodies of a part make the mesh (sldprt2glb.select_bodies): a *-Partition body is the final state and every distinct one is used;
without one the body with the most faces stays the choice; a part reduced to a body that covers much less than all bodies is named."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src'))
import numpy as np
import sldprt2glb as S

class FakeBrep:
    def __init__(self, lo, hi): self.N = {1: {'name': 'POINT', 'pvec': list(lo)}, 2: {'name': 'POINT', 'pvec': list(hi)}}
def body(name, nf, lo, hi, history=False, k=0):
    br = FakeBrep(lo, hi); return dict(name=name, k=k, br=br, nf=nf, box=S.body_box(br), history=history)

board = body('Config-0-Partition', 10, (0, 0, 0), (0.057, 0.102, 0.0017))
part_a = body('Config-0-FeatureBodies/LocalBodies', 772, (0.01, 0.01, 0.0017), (0.016, 0.056, 0.004), k=1)
part_b = body('Config-0-FeatureBodies/LocalBodies', 772, (0.01, 0.01, 0.0017), (0.016, 0.056, 0.004), k=2)   # a repeat of part_a

# the board has few faces: it must still win over a component body when it is the Partition body
ch, rule = S.select_bodies([part_a, board, part_b])
assert rule == 'partition' and ch == [board], (rule, len(ch))

# several distinct Partition bodies are all used; a repeated one is used once
other = body('Config-0-Partition', 30, (0.2, 0, 0), (0.25, 0.05, 0.01), k=1)
dup = body('Config-0-Partition', 10, (0, 0, 0), (0.057, 0.102, 0.0017), k=2)
ch, rule = S.select_bodies([board, other, dup]); assert rule == 'partition' and len(ch) == 2

# no Partition body: the largest by faces, as before (a single-body part is unchanged)
ch, rule = S.select_bodies([part_a, body('Config-0-FeatureBodies/LocalBodies', 40, (0, 0, 0), (0.001, 0.001, 0.001), k=3)])
assert rule == 'single-largest' and ch == [part_a]
ch, rule = S.select_bodies([body('Config-0-ResolvedFeatures', 5, (0, 0, 0), (1, 1, 1), history=True)]); assert rule == 'feature-history'

# the coverage warning: names a many-body part reduced to one small body, and stays silent otherwise
assert S.cover_warning([board], [board, part_a, part_b])                     # components stand proud of the board (z): named, so a person decides board only or board with components
big = body('Config-0-FeatureBodies/LocalBodies', 3, (0, 0, 0), (0.057, 0.104, 0.027), k=4)
w = S.cover_warning([board], [board, big]); assert w and '2 distinct bodies' in w, w
assert S.cover_warning([board, big], [board, big]) is None
assert S.cover_warning([board], [board, dup]) is None                        # the same body twice is one body
print('ok')
