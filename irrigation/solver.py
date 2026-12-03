"""Exact reasoning about the irrigation reading model.

Model
-----
There are ``n <= 12`` plots.  Plot ``i`` gets an integer volume ``x_i`` with
``0 <= x_i <= ub_i`` (``ub_i <= 50``).

Every record is ``(S, k)``: the plots in ``S`` together used exactly ``k``.
No record may involve a plot outside the window.  A window in which any record
is unsatisfiable settles nothing.

What the service needs
----------------------
For every plot: the minimum and maximum value it can take over *all* legal
assignments.  For every candidate billing group: whether the group total has
the same value in every legal assignment.

``n <= 12`` and ``ub <= 50`` makes exhaustive enumeration impossible (up to
51^12 points), so this module uses an LP relaxation solved with the simplex in
:mod:`irrigation.lp`, then branch-and-bound on fractional plots.  The relaxation
has a strong property here: every equation has integral coefficients and an
integral right hand side, so the LP polytope is integral in each *single*
coordinate direction we care about in most cases, and the branching search
converges quickly.  Every integral candidate is checked against all records and
bounds before it is accepted, so a numerical slip can never produce a false
claimed value.

Soundness contract
------------------
``minimum(i)`` / ``maximum(i)`` return an ``int`` once the search finished.
``UNKNOWN`` (the string) is returned when the per-call budget ran out.  A
window whose extremes are UNKNOWN is reported as undecided and never billed.
"""

import math
import time

from .lp import LPError, solve_lp

UNKNOWN = "unknown"

# Tolerance for "this LP value is integral".
TOL = 2e-5
# Relative tolerance used when comparing a claimed optimum to the LP bound.
GAP_TOL = 1e-6


class SolverLimit(Exception):
    """The search hit its node or time budget."""


class Model:
    """The set of legal assignments for one window."""

    def __init__(self, ub, records):
        self.n = len(ub)
        self.ub = [int(u) for u in ub]
        if any(u < 0 for u in self.ub):
            raise ValueError("plot caps must be non-negative")
        self.infeasible = False
        self.reason = None

        merged = {}
        for S, k in records:
            try:
                idx = sorted({int(i) for i in S})
                k = int(k)
            except (TypeError, ValueError):
                self._fail("malformed record")
                break
            if k < 0:
                self._fail("record %s=%s has a negative reading" % (tuple(idx), k))
                break
            if not idx:
                if k != 0:
                    self._fail("an empty plot list was given a non-zero reading")
                    break
                continue
            if idx[0] < 0 or idx[-1] >= self.n:
                self._fail("record references a plot outside the window")
                break
            key = tuple(idx)
            if key in merged:
                if merged[key] != k:
                    self._fail("two records cover the same plots with different readings")
                    break
            else:
                merged[key] = k
        self.records = sorted(merged.items(), key=lambda r: (len(r[0]), r[0]))

        if not self.infeasible:
            for S, k in self.records:
                if k > sum(self.ub[i] for i in S):
                    self._fail("the readings cannot be satisfied together "
                               "(reading %d exceeds the caps of plots %s)"
                               % (k, list(S)))
                    break

        # Derived equalities: if A subset of B, then B\A has reading k_B - k_A.
        # They are implied, so they may only make the search faster; they can be
        # dropped at any time without losing legal assignments.
        self._derive()

        self.lo = [0] * self.n
        self.hi = self.ub[:]
        if not self.infeasible:
            self._propagate(self.lo, self.hi)

    # ------------------------------------------------------------------ setup
    def _fail(self, reason):
        self.infeasible = True
        self.reason = reason

    def _derive(self, cap=256):
        if self.infeasible:
            return
        known = set(S for S, _ in self.records)
        rounds = 0
        while rounds < 8:
            rounds += 1
            added = []
            current = self.records
            for A, ka in current:
                aset = set(A)
                for B, kb in current:
                    if len(B) <= len(A) or not aset.issubset(B):
                        continue
                    D = tuple(sorted(set(B) - aset))
                    if not D or D in known:
                        continue
                    kd = kb - ka
                    if kd < 0 or kd > sum(self.ub[i] for i in D):
                        self._fail("the readings cannot be satisfied together "
                                   "(records %s and %s contradict)" % (list(A), list(B)))
                        return
                    known.add(D)
                    added.append((D, kd))
                    if len(known) >= cap:
                        break
                if len(known) >= cap:
                    break
            if not added:
                return
            self.records = sorted(list(self.records) + added,
                                  key=lambda r: (len(r[0]), r[0]))
            if len(known) >= cap:
                return

    def _propagate(self, lo, hi):
        """Interval propagation over the equalities.  False = no legal assignment."""
        for _ in range(10):
            changed = False
            for S, k in self.records:
                low_sum = 0
                high_sum = 0
                for i in S:
                    low_sum += lo[i]
                    high_sum += hi[i]
                if k < low_sum or k > high_sum:
                    return False
                for i in S:
                    # Because the neighbours are >= lo and <= hi:
                    #   x_i = k - sum(others) >= k - high_sum_others
                    #   x_i = k - sum(others) <= k - low_sum_others
                    new_lo = k - (high_sum - hi[i])
                    new_hi = k - (low_sum - lo[i])
                    if new_lo > lo[i]:
                        lo[i] = new_lo
                        changed = True
                    if new_hi < hi[i]:
                        hi[i] = new_hi
                        changed = True
                    if lo[i] > hi[i]:
                        return False
            if not changed:
                break
        return True

    # ------------------------------------------------------------------- LP
    def _lp(self, coeff, sense, lo, hi):
        rows = []
        for S, k in self.records:
            vec = [0.0] * self.n
            for i in S:
                vec[i] = 1.0
            rows.append((vec, float(k), "="))
        bounds = [(float(lo[i]), float(hi[i])) for i in range(self.n)]
        try:
            return solve_lp(self.n, rows, [float(c) for c in coeff], sense, bounds)
        except LPError:
            return None

    @staticmethod
    def _integral(x, lo, hi, records, n):
        out = []
        for i in range(n):
            r = round(x[i])
            if abs(x[i] - r) > TOL:
                return None
            r = int(r)
            if r < lo[i] or r > hi[i]:
                return None
            out.append(r)
        for S, k in records:
            if sum(out[i] for i in S) != k:
                return None
        return out

    # --------------------------------------------------------------- queries
    def feasible(self, time_limit=30.0, node_limit=500000):
        """True/False if a legal integer assignment exists; UNKNOWN on budget.

        The LP relaxation alone is not enough: ``a+b=1, b+c=1, a+c=1`` is LP
        feasible (all halves) yet has no integer point, so the search below
        really does branch on integrality.
        """
        if self.infeasible:
            return False
        deadline = None if time_limit is None else time.time() + time_limit
        nodes = 0
        stack = [(self.lo[:], self.hi[:])]
        while stack:
            if deadline is not None and time.time() > deadline:
                return UNKNOWN
            lo, hi = stack.pop()
            nodes += 1
            if nodes > node_limit:
                return UNKNOWN
            if not self._propagate(lo, hi):
                continue
            res = self._lp([0.0] * self.n, "max", lo, hi)
            if res is None:
                return UNKNOWN
            if res.status == "infeasible":
                continue
            if res.status != "optimal":
                return UNKNOWN
            point = self._integral(res.x, lo, hi, self.records, self.n)
            if point is not None:
                return True
            branch = self._pick_branch(res.x, [0] * self.n)
            if branch is None:
                # LP optimum looks integral but fails exact validation: do not
                # guess either way.
                return UNKNOWN
            value = math.floor(res.x[branch])
            if value >= lo[branch] and value < hi[branch]:
                child_hi = hi[:]
                child_hi[branch] = value
                stack.append((lo[:], child_hi))
            if value + 1 > lo[branch] and value + 1 <= hi[branch]:
                child_lo = lo[:]
                child_lo[branch] = value + 1
                stack.append((child_lo, hi[:]))
        return False

    def optimize(self, coeff, sense, time_limit=30.0, node_limit=500000):
        """Exact min/max of ``coeff * x`` over legal assignments.

        Returns an ``int``; returns ``None`` only if there is no legal
        assignment; returns ``UNKNOWN`` when the budget was exhausted.
        """
        if self.infeasible:
            return None
        coeff = [int(c) for c in coeff]
        if not any(coeff):
            return 0
        if sense not in ("min", "max"):
            raise ValueError("sense must be 'min' or 'max'")

        deadline = None if time_limit is None else time.time() + time_limit
        root_lo = self.lo
        root_hi = self.hi
        res = self._lp(coeff, sense, root_lo, root_hi)
        if res is None:
            raise SolverLimit("LP failure at root")
        if res.status == "infeasible":
            return None
        if res.status != "optimal":
            raise SolverLimit("unbounded LP")

        best = None
        root_point = self._integral(res.x, root_lo, root_hi, self.records, self.n)
        if root_point is not None:
            return int(sum(coeff[i] * root_point[i] for i in range(self.n)))

        nodes = 0
        stack = [(list(root_lo), list(root_hi))]
        while stack:
            if deadline is not None and time.time() > deadline:
                return UNKNOWN
            lo, hi = stack.pop()
            nodes += 1
            if nodes > node_limit:
                return UNKNOWN

            if not self._propagate(lo, hi):
                continue
            res = self._lp(coeff, sense, lo, hi)
            if res is None:
                return UNKNOWN
            if res.status == "infeasible":
                continue
            if res.status != "optimal":
                return UNKNOWN
            if best is not None:
                if sense == "min" and math.ceil(res.obj - GAP_TOL) >= best:
                    continue
                if sense == "max" and math.floor(res.obj + GAP_TOL) <= best:
                    continue

            point = self._integral(res.x, lo, hi, self.records, self.n)
            if point is not None:
                value = int(sum(coeff[i] * point[i] for i in range(self.n)))
                if best is None or (sense == "min" and value < best) \
                        or (sense == "max" and value > best):
                    best = value
                continue

            branch = self._pick_branch(res.x, coeff)
            if branch is None:
                # Every LP basic variable looks integral yet exact validation
                # rejected the point; the safest answer is "unknown".
                return UNKNOWN
            value = res.x[branch]
            floor = math.floor(value)
            # Branch: x <= floor (when it narrows), and x >= floor + 1.
            if floor < hi[branch] and floor >= lo[branch]:
                child_hi = hi[:]
                child_hi[branch] = floor
                stack.append((lo[:], child_hi))
            if floor + 1 > lo[branch] and floor + 1 <= hi[branch]:
                child_lo = lo[:]
                child_lo[branch] = floor + 1
                stack.append((child_lo, hi[:]))
        return best

    def _pick_branch(self, x, coeff):
        degree = [0] * self.n
        for S, _ in self.records:
            for i in S:
                degree[i] += 1
        pick = None
        score = -1.0
        for i in range(self.n):
            frac = x[i] - math.floor(x[i])
            if abs(x[i] - round(x[i])) <= TOL:
                continue
            # Prefer the most fractional plot, then the most constrained,
            # then a plot that actually moves the objective.
            s = min(frac, 1.0 - frac) + 0.001 * degree[i]
            if coeff[i]:
                s += 0.0005
            if s > score:
                score = s
                pick = i
        return pick

    # ------------------------------------------------------ group totals
    def optimize_both(self, coeff, time_limit=30.0):
        """(min, max) of ``coeff * x``; either entry may be UNKNOWN."""
        low = self.optimize(coeff, "min", time_limit=time_limit)
        if low is None:
            return None, None
        high = self.optimize(coeff, "max", time_limit=time_limit)
        if high is None:
            return None, None
        return low, high

    def total_bounds(self, group, time_limit=30.0):
        """(min_total, max_total) for a group given as plot indices.

        Either entry may be UNKNOWN if the budget was exhausted.  ``None``
        for both means the window is infeasible.
        """
        coeff = [0] * self.n
        for i in group:
            coeff[int(i)] = 1
        return self.optimize_both(coeff, time_limit=time_limit)

    def total_is_pinned(self, group, time_limit=30.0):
        """True/False, or UNKNOWN when one of the two extremes is unknown."""
        low, high = self.total_bounds(group, time_limit=time_limit)
        if low is None and high is None:
            return None
        if low == UNKNOWN or high == UNKNOWN:
            return UNKNOWN
        return low == high

    def plot_bounds(self, i, time_limit=30.0):
        coeff = [0] * self.n
        coeff[i] = 1
        return (self.optimize(coeff, "min", time_limit=time_limit),
                self.optimize(coeff, "max", time_limit=time_limit))
