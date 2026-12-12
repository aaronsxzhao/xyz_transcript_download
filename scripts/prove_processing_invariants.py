"""Check integer and state predicates, independently of any provider.

Run with an isolated z3-solver installation. No runtime dependency.
UNSAT proves only the named formulas under their assumptions. The tests in
tests/test_release_properties.py exercise the adapters and failure paths.
"""
from pathlib import Path
import sys

from z3 import And, If, Ints, Not, Or, Solver, unsat

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from coverage_ledger import ITEM_LIMIT, _meets_ninety_percent


def prove(name, assumptions, property_):
    solver = Solver()
    solver.add(*assumptions, Not(property_))
    result = solver.check()
    if result != unsat:
        raise AssertionError((name, result, solver.model() if str(result) == 'sat' else solver.reason_unknown()))
    print(name, 'UNSAT')


def main():
    covered, total, unchecked, contradicted = Ints('covered total unchecked contradicted')
    bounds = [total >= 0, covered >= 0, unchecked >= 0, contradicted >= 0,
              covered + unchecked + contradicted <= total]
    count_ok = _meets_ninety_percent(covered, total)
    prove('threshold equals ceil(9n/10)', bounds, count_ok == (covered >= (9 * total + 9) / 10))
    accepted = And(total > 0, unchecked == 0, contradicted == 0, count_ok)
    prove('no empty, unchecked or contradicted acceptance', bounds,
          Not(And(accepted, Or(total == 0, unchecked > 0, contradicted > 0))))
    prove('losing a supported item cannot improve coverage', bounds + [covered > 0],
          (covered - 1) * total < covered * total)

    # Each item is assigned once by the disjoint [i * limit, (i+1) * limit) ranges.
    n, reused, i, j = Ints('n reused i j')
    batches = lambda size: (size + ITEM_LIMIT - 1) / ITEM_LIMIT
    remaining = n - reused
    valid = [n >= 0, reused >= 0, reused <= n]
    prove('repacking never increases batch count', valid, batches(remaining) <= batches(n))
    prove('minimal number of match batches', valid, And(
        (batches(remaining) - 1) * ITEM_LIMIT < remaining, remaining <= batches(remaining) * ITEM_LIMIT))
    prove('unique batch for every unmatched position', valid + [0 <= i, i < remaining],
          And(i / ITEM_LIMIT < batches(remaining),
              (j == i / ITEM_LIMIT) == And(j * ITEM_LIMIT <= i, i < (j + 1) * ITEM_LIMIT)))

    length, start, limit, end = Ints('length start limit end')
    window = If(length - start < limit, length - start, limit)
    prove('source window advances without overshooting', [0 <= start, start < length, limit >= 1,
          1 <= end, end <= window], And(start < start + end, start + end <= length))
    # For monotonically ordered snapshots, keep the greatest server timestamp.
    a, b, c = Ints('a b c')
    newest = lambda x, y: If(x > y, x, y)
    prove('newest timestamp is order independent', [], And(
        newest(a, b) == newest(b, a), newest(newest(a, b), c) == newest(a, newest(b, c)),
        newest(a, a) == a))
    # This models distinct server events at microsecond precision, excluding
    # ties, optimistic client-only records and the display of partial progress.
    prove('microsecond order across millisecond boundaries', [a < b, a >= 0],
          (a / 1000) * 1000 + a % 1000 < (b / 1000) * 1000 + b % 1000)


if __name__ == '__main__':
    main()
