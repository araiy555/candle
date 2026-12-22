import random

from candle import hmm


def test_finds_calm_and_rough_states_without_looking_ahead():
    rnd = random.Random(1)
    xs, truth = [], []
    for block in range(40):
        rough = block % 2 == 1
        for _ in range(50):
            xs.append(rnd.gauss(0, 0.03 if rough else 0.006))
            truth.append(1 if rough else 0)
    p = hmm.fit(xs, iters=30)
    assert p["var"][0] < p["var"][1]
    probs = hmm.filtered(xs, p)
    hit = sum((pr[1] > 0.5) == (t == 1) for pr, t in zip(probs, truth)) / len(xs)
    assert hit > 0.85
    # 前向きの推定は、後ろのデータを変えても前の答えが変わらない
    probs2 = hmm.filtered(xs[:1000] + [0.5] * 100, p)
    assert probs2[:1000] == probs[:1000]
