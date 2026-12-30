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
ch, rule, info = S.select_bodies([part_a, board, part_b])
assert rule == 'partition-plus-components' and board in ch and part_a in ch and len(ch) == 2, (rule, len(ch))
assert S.cover_warning(ch, [part_a, board, part_b]) is None                  # the merged result covers all bodies
# a Partition body that already covers everything stays alone
ch, rule, info = S.select_bodies([board, body('Config-0-FeatureBodies/LocalBodies', 9, (0.01, 0.01, 0.0), (0.02, 0.02, 0.001), k=7)])
assert rule == 'partition' and ch == [board] and info['nested'] is None
# stacked history: LocalBodies nest into each other -> Partition only, and the warning stays
hist = [body('Config-0-FeatureBodies/LocalBodies', 10 + i, (0, 0, 0), (0.05 + 0.002 * i, 0.05 + 0.002 * i, 0.05 + 0.03 * i), k=10 + i) for i in range(6)]
small = body('Config-0-Partition', 12, (0, 0, 0), (0.01, 0.01, 0.01), k=20)
ch, rule, info = S.select_bodies([small] + hist)
assert rule == 'partition-history' and ch == [small] and info['nested'] > 0.5 and S.cover_warning(ch, [small] + hist), (rule, info)

# several distinct Partition bodies are all used; a repeated one is used once
other = body('Config-0-Partition', 30, (0.2, 0, 0), (0.25, 0.05, 0.01), k=1)
dup = body('Config-0-Partition', 10, (0, 0, 0), (0.057, 0.102, 0.0017), k=2)
ch, rule, info = S.select_bodies([board, other, dup]); assert rule == 'partition' and len(ch) == 2

# no Partition body: the largest by faces, as before (a single-body part is unchanged)
ch, rule, info = S.select_bodies([part_a, body('Config-0-FeatureBodies/LocalBodies', 40, (0, 0, 0), (0.001, 0.001, 0.001), k=3)])
assert rule == 'single-largest' and ch == [part_a]
ch, rule, info = S.select_bodies([body('Config-0-ResolvedFeatures', 5, (0, 0, 0), (1, 1, 1), history=True)]); assert rule == 'feature-history'

# the coverage warning: names a many-body part reduced to one small body, and stays silent otherwise
assert S.cover_warning([board], [board, part_a, part_b])                     # components stand proud of the board (z): named, so a person decides board only or board with components
big = body('Config-0-FeatureBodies/LocalBodies', 3, (0, 0, 0), (0.057, 0.104, 0.027), k=4)
w = S.cover_warning([board], [board, big]); assert w and '2 distinct bodies' in w, w
assert S.cover_warning([board, big], [board, big]) is None
assert S.cover_warning([board], [board, dup]) is None                        # the same body twice is one body
print('ok')
# a Move/Copy Body part: the final body in -Partition, and the same body at its old place (clear of it) as a LocalBodies body: only the Partition body is the part
label_final = body('Config-0-Partition', 6, (0.06374, 0.08532, -0.14905), (0.08914, 0.09485, -0.14892), k=30)
label_old = body('Config-0-FeatureBodies/LocalBodies', 103, (0, 0, 0), (0.0254, 0.00952, 0.00013), k=31)
ch, rule, info = S.select_bodies([label_old, label_final])
assert rule == 'partition-moved-copy' and ch == [label_final] and info['displaced'] == 1, (rule, info)
assert S.cover_warning(ch, [label_old, label_final])            # still named: the part has a second body the output leaves out
# a component that overlaps or touches the board still joins it, a stray one far from it does not
stray = body('Config-0-FeatureBodies/LocalBodies', 50, (0.5, 0.5, 0.5), (0.51, 0.51, 0.51), k=40)
ch, rule, info = S.select_bodies([part_a, board, stray])
assert rule == 'partition-plus-components' and part_a in ch and stray not in ch and info['displaced'] == 1, (rule, len(ch), info)
print('body selection ok')
