"""Legacy forecasts using a shared interpolation of the expected rank curve."""

from collections import namedtuple

import numpy as np
from numba import njit


@njit
def E(delta: float):
    return 1 / (1 + 10 ** (-delta / 400))


@njit(cache=True)
def f(k: int):
    p = 5.0 / 7.0
    return 1 / (1 + 1 * (1 - p**k) / (1 - p))


@njit
def rating_weight(rating, offset):
    exponent = (float(rating) - offset) / 400
    # Keep weights and their ratios within the normal float64 range.
    return 10.0**exponent if -150 <= exponent <= 150 else 0.0


@njit
def rank_probability_sum(ratings, weights, rating, weight, e_rank):
    if weights.size and weight:
        for w in weights:
            e_rank += w / (w + weight)
    else:
        for r in ratings:
            e_rank += E(r - rating)
    return e_rank


@njit
def enough_rating_for_rank_mean(ratings, weights, rating, offset, rank_mean):
    weight = rating_weight(rating, offset) if weights.size else 0.0
    return rank_probability_sum(ratings, weights, rating, weight, 1.0) < rank_mean


# The shared sum S(x) = sum(w_i / (w_i + w(x))) is smooth in rating space.
# Interpolate at eight Chebyshev roots per 32-point interval, on first use.
_LIMIT = 10000
_LOW = -5000
_HIGH = 15000
_WIDTH = 32
_ORDER = 8
_ANGLES = np.pi * (np.arange(_ORDER) + 0.5) / _ORDER
_NODES = np.cos(_ANGLES)
_TRANSFORM = (2.0 / _ORDER) * np.cos(np.outer(np.arange(_ORDER), _ANGLES))
_TRANSFORM[0] *= 0.5
_POWER = np.zeros((_ORDER, _ORDER))
for degree, unit in enumerate(np.eye(_ORDER)):
    _POWER[: degree + 1, degree] = np.polynomial.chebyshev.cheb2poly(unit)

_Field = namedtuple("_Field", "ranks ratings weights offset first exact")
_Curve = namedtuple("_Curve", "weights numerators coefficients")


@njit(fastmath={"reassoc", "contract"}, error_model="numpy")
def _sample(weights, numerators, candidate):
    # Only interpolation samples may reorder additions. Exact checks retain input order.
    total = 0.0
    for i in range(len(weights)):
        total += numerators[i] / (weights[i] + candidate)
    return total


@njit
def _interpolate(curve, block):
    center = _LOW + (block + 0.5) * _WIDTH
    values = np.empty(_ORDER)
    for k in range(_ORDER):
        weight = rating_weight(center + _NODES[k] * _WIDTH / 2, _LIMIT)
        values[k] = _sample(curve.weights, curve.numerators, weight)

    # Convert Chebyshev coefficients to powers once per interval.
    coefficients = np.empty(_ORDER)
    for j in range(_ORDER):
        c = 0.0
        for k in range(_ORDER):
            c += _TRANSFORM[j, k] * values[k]
        coefficients[j] = c
    for j in range(_ORDER):
        c = 0.0
        for k in range(j, _ORDER, 2):
            c += _POWER[j, k] * coefficients[k]
        curve.coefficients[block, j] = c


@njit(inline="always")
def _polynomial(table, block, rating):
    # Estrin's scheme evaluates the four linear terms independently.
    t = (rating - (_LOW + (block + 0.5) * _WIDTH)) * (2 / _WIDTH)
    p0 = table[block, 0] + t * table[block, 1]
    p1 = table[block, 2] + t * table[block, 3]
    p2 = table[block, 4] + t * table[block, 5]
    p3 = table[block, 6] + t * table[block, 7]
    t2 = t * t
    return (p0 + t2 * p1) + (t2 * t2) * (p2 + t2 * p3)


@njit(inline="always")
def _estimate(curve, rating):
    block = int((rating - _LOW) / _WIDTH)
    if np.isnan(curve.coefficients[block, 0]):
        _interpolate(curve, block)
    return _polynomial(curve.coefficients, block, rating)


@njit
def _exact_mean(field, i):
    key = field.first[i]
    if field.exact[key] < 0:
        weight = field.weights[i] if field.weights.size else 0.0
        expected = rank_probability_sum(field.ratings, field.weights, field.ratings[i], weight, 0.0)
        field.exact[key] = expected + 0.5
    return (field.ranks[i] * field.exact[key]) ** 0.5


@njit
def _target_order(field, curve, error):
    n = len(field.ranks)
    targets = np.empty(2 * n)
    radius = 0.0
    expected = 0.0
    for i in range(n):
        rank = field.ranks[i]
        if error:
            if field.first[i] == i:
                expected = _estimate(curve, field.ratings[i]) + 0.5
            targets[i] = (rank * expected) ** 0.5
            # Rationalizing the difference of the two square roots bounds the target error.
            radius = max(radius, error * (1 + rank / targets[i]))
        else:
            targets[i] = _exact_mean(field, i)
        targets[n + i] = rank + 0.5

    # Stable field-major sort matches the original (target, field, index) tie break.
    order = np.argsort(targets, kind="mergesort")
    if not error:
        return targets, order

    # The window carries over between targets. Resolve any overlapping uncertainty
    # intervals before searching, except for targets known to be identical.
    changed = False
    start = 0
    while start < len(order):
        i = order[start]
        stop = start + 1
        ambiguous = False
        while stop < len(order) and targets[order[stop]] - targets[order[stop - 1]] <= 2 * radius:
            j = order[stop]
            if (i < n) != (j < n) or (
                i < n and (field.ranks[i] != field.ranks[j] or field.ratings[i] != field.ratings[j])
            ):
                ambiguous = True
            stop += 1
        if ambiguous:
            for index in range(start, stop):
                j = order[index]
                if j < n:
                    targets[j] = _exact_mean(field, j)
                    changed = True
        start = stop
    if changed:
        order = np.argsort(targets, kind="mergesort")
    return targets, order


@njit(inline="always")
def _enough(field, curve, candidate, target, column, i, guard):
    if guard:
        # The expanding search window can probe below the interpolation range.
        if _LOW <= candidate < _HIGH:
            total = 1.0 + _estimate(curve, candidate)
            if abs(total - target) > guard:
                return total < target
        if column == 0:
            target = _exact_mean(field, i)
    return enough_rating_for_rank_mean(field.ratings, field.weights, candidate, field.offset, target)


@njit(cache=True)
def calculate_expected_ratings(ranks, ratings, rating_limit=10000):
    """Return expected rating and performance with the legacy search and rounding boundaries."""
    n = len(ranks)
    if n != len(ratings):
        raise ValueError("one old rating is required per rank")
    offset = float(rating_limit)
    interpolate = rating_limit == _LIMIT and n <= 100000
    weights = np.empty(n)
    first = np.empty(n, dtype=np.int64)
    unique = np.empty(n)
    numerators = np.empty(n)
    groups = 0
    for i in range(n):
        if ranks[i] <= 0:
            raise ValueError("ranks must be positive")
        rating = ratings[i]
        if not (_LOW <= rating < _HIGH and 1 <= ranks[i] <= 1e9):
            interpolate = False
        weights[i] = rating_weight(rating, offset)
        # Input is normally sorted by rating. Only merge consecutive duplicates.
        if i and rating == ratings[i - 1]:
            first[i] = first[i - 1]
        else:
            first[i] = i
            unique[groups] = weights[i]
            groups += 1
        numerators[groups - 1] = (i - first[i] + 1) * weights[i]
    if not interpolate and np.any(weights == 0):
        weights = np.empty(0)

    field = _Field(ranks, ratings, weights, offset, first, np.full(n, -1.0))
    table = np.full(((_HIGH - _LOW) // _WIDTH + 1, _ORDER), np.nan)
    curve = _Curve(unique[:groups], numerators[:groups], table)
    # Interpolation contributes < 7e-14 per term in exact arithmetic. Allow extra
    # for weight evaluation, polynomial arithmetic and the ordered float64 sum.
    error = (n + 1) * (4e-12 + 4 * n * np.finfo(np.float64).eps) if interpolate else 0.0
    targets, order = _target_order(field, curve, error)

    result = np.empty((n, 2))
    window = right = offset
    for key in order:
        target = targets[key]
        column = int(key >= n)
        i = key - column * n
        guard = error
        if error and column == 0:
            guard *= 2 + ranks[i] / target

        while right - window > 0 and _enough(field, curve, right - window, target, column, i, guard):
            window *= 2
        # Subnormal steps preserve legacy rounding. A zero window could never expand again.
        half_window = window / 2
        if half_window > 0 and not _enough(field, curve, right - half_window, target, column, i, guard):
            window = half_window
        left = max(right - window, 0)

        # Most windows fit in one initialized interval. Reuse its polynomial until
        # a close comparison requires the ordered sum in the general loop below.
        if error:
            block = int((right - _LOW) / _WIDTH)
            if int((left - _LOW) / _WIDTH) == block and not np.isnan(table[block, 0]):
                while right - left > 1e-3:
                    middle = (left + right) / 2
                    total = 1.0 + _polynomial(table, block, middle)
                    if abs(total - target) <= guard:
                        break
                    if total < target:
                        right = middle
                    else:
                        left = middle
        while right - left > 1e-3:
            middle = (left + right) / 2
            if _enough(field, curve, middle, target, column, i, guard):
                right = middle
            else:
                left = middle
        result[i, column] = right
    return result


def warmup():
    """Populate the disk cache using the same signatures as the management command."""
    ranks = np.array([1, 2])
    calculate_expected_ratings(ranks, np.array([1400, 1500]))
    calculate_expected_ratings(ranks, np.array([1400.5, 1500.5]))
    f(1)
