"""A small dense two-phase simplex used by the irrigation solver.

Only standard Python is required.  The model solved here has the form

    maximise / minimise   c * x
    subject to            A_eq x = b
                          0 <= x_i <= hi_i

with all data integral.  Floats are used internally; every answer that leaves
this module is checked by the caller before it is treated as exact.
"""

import math

EPS = 1e-9
MAXIT = 50000


class LPError(Exception):
    """Raised when the simplex fails numerically or hits an iteration cap."""


class LPResult:
    __slots__ = ("status", "obj", "x", "tableau", "basis", "cols", "width")

    def __init__(self, status, obj=None, x=None, tableau=None, basis=None,
                 cols=None, width=0):
        self.status = status          # 'optimal' | 'infeasible' | 'unbounded'
        self.obj = obj
        self.x = x
        self.tableau = tableau
        self.basis = basis
        self.cols = cols
        self.width = width


def _pivot(T, basis, leave, enter, width):
    piv = T[leave][enter]
    if abs(piv) < 1e-12:
        raise LPError("zero pivot")
    row = T[leave]
    for j in range(width + 1):
        row[j] /= piv
    for i, ri in enumerate(T):
        if i == leave:
            continue
        f = ri[enter]
        if f > EPS or f < -EPS:
            for j in range(width + 1):
                ri[j] -= f * row[j]
    basis[leave] = enter


def _build(n, rows, bounds):
    """Build the standard-form tableau.

    rows: iterable of (coefs, rhs, sense) with sense '=', '<=' or '>='.
    bounds: list of (lo, hi) with hi finite.
    """
    eqs = []
    for coefs, rhs, sense in rows:
        c = [float(v) for v in coefs]
        if sense == "=":
            eqs.append((c, 0, float(rhs)))
        elif sense == "<=":
            eqs.append((c, +1, float(rhs)))
        elif sense == ">=":
            eqs.append((c, -1, float(rhs)))
        else:
            raise LPError("bad row sense")
    for i, (lo, hi) in enumerate(bounds):
        if lo != 0:
            c = [0.0] * n
            c[i] = 1.0
            eqs.append((c, -1, float(lo)))       # x_i - s = lo
        if hi is not None:
            c = [0.0] * n
            c[i] = 1.0
            eqs.append((c, +1, float(hi)))       # x_i + s = hi
    m = len(eqs)
    nslack = sum(1 for e in eqs if e[1] != 0)
    N = n + nslack
    total = N + m
    T = []
    slack_index = 0
    for r, (c, sign, rhs) in enumerate(eqs):
        row = [0.0] * (total + 1)
        row[0:n] = c
        row[total] = rhs
        if sign != 0:
            row[n + slack_index] = float(sign)
            slack_index += 1
        if row[total] < 0:
            row = [-v for v in row]
        row[N + r] = 1.0
        T.append(row)
    return T, [N + r for r in range(m)], N, total, m


def solve_lp(n, rows, coeff, sense, bounds):
    """Solve the LP described above.  `bounds` must give finite upper bounds."""
    coeff = [float(c) for c in coeff]
    T, basis, N, total, m = _build(n, rows, bounds)
    artificial = set(range(N, total))

    # ---- phase 1: maximise -sum(artificial variables) = minimise their sum
    c1 = [0.0] * total
    for i in range(m):
        c1[N + i] = -1.0
    it = 0
    while True:
        it += 1
        if it > MAXIT:
            raise LPError("phase-1 iteration limit")
        enter = -1
        for j in range(total):
            if j in artificial:
                continue
            z = c1[j]
            for i in range(m):
                z -= c1[basis[i]] * T[i][j]
            if z > 1e-8:
                enter = j
                break
        if enter < 0:
            break
        leave = -1
        best = None
        for i in range(m):
            a = T[i][enter]
            if a > 1e-8:
                ratio = T[i][total] / a
                if (best is None or ratio < best - 1e-9 or
                        (abs(ratio - best) <= 1e-9 and basis[i] < basis[leave])):
                    best = ratio
                    leave = i
        if leave < 0:
            raise LPError("phase-1 unbounded ray")
        _pivot(T, basis, leave, enter, total)

    for i in range(m):
        if basis[i] >= N and T[i][total] > 1e-7:
            return LPResult("infeasible")
    # Drive zero-valued artificials out of the basis so phase 2 can ignore them.
    for i in range(m):
        if basis[i] >= N:
            for j in range(N):
                if abs(T[i][j]) > 1e-7:
                    _pivot(T, basis, i, j, total)
                    break

    # ---- phase 2
    c2 = [0.0] * total
    sgn = 1.0 if sense == "max" else -1.0
    for i in range(n):
        c2[i] = sgn * coeff[i]
    it = 0
    while True:
        it += 1
        if it > MAXIT:
            raise LPError("phase-2 iteration limit")
        enter = -1
        for j in range(total):
            if j in artificial:
                continue
            z = c2[j]
            for i in range(m):
                z -= c2[basis[i]] * T[i][j]
            if z > 1e-8:
                enter = j
                break
        if enter < 0:
            break
        leave = -1
        best = None
        for i in range(m):
            a = T[i][enter]
            if a > 1e-8:
                ratio = T[i][total] / a
                if (best is None or ratio < best - 1e-9 or
                        (abs(ratio - best) <= 1e-9 and basis[i] < basis[leave])):
                    best = ratio
                    leave = i
        if leave < 0:
            return LPResult("unbounded")
        _pivot(T, basis, leave, enter, total)

    x = [0.0] * n
    for i in range(m):
        b = basis[i]
        if b < n:
            x[b] = T[i][total]
    obj = sum(coeff[i] * x[i] for i in range(n))
    return LPResult("optimal", obj, x, T, basis, None, total)
