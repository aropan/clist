"""Division performances and weighted problem difficulty ratings."""

import math
from collections import Counter
from functools import lru_cache

import numpy as np

from utils.rating import (
    RATING_PROBABILITY_THRESHOLD,
    RATING_SCALE,
    RATING_SEARCH_MAX,
    RATING_SEARCH_STEPS,
    get_weighted_rating,
)

# All possible binary search midpoints are interior nodes of this grid.
_CELLS = 1 << RATING_SEARCH_STEPS
_STEP = RATING_SEARCH_MAX / _CELLS
_MIN_FFT_SIZE = 24
_MIN_VECTOR_SIZE = 32


@lru_cache(maxsize=2)
def _kernel_spectrum(half_period):
    offsets = np.arange(-half_period, half_period, dtype=float)
    probabilities = 1 / (1 + 10 ** (offsets * (_STEP / RATING_SCALE)))
    return np.fft.rfft(np.fft.ifftshift(probabilities))


def _expected_scores(ratings):
    # Shift the extended rating range [-5000, 10000] by one grid length.
    # Every query minus source index then lies strictly inside one half-period.
    pad = _CELLS if min(ratings) < 0 or max(ratings) > RATING_SEARCH_MAX else 0
    half_period = _CELLS + pad
    last = _CELLS + 2 * pad
    x = np.asarray(ratings, dtype=float) / _STEP + pad

    # Distribute each rating over four adjacent grid nodes by cubic Lagrange interpolation.
    start = np.clip(x.astype(np.intp) - 1, 0, last - 3)
    t = x - start
    a = (t - 1) * (t - 2) / 6
    b = t * (t - 3) / 2
    histogram = np.zeros(last + 1)
    for i, weight in enumerate((a * (3 - t), b * (t - 2), b * (1 - t), a * t)):
        histogram += np.bincount(start + i, weights=weight, minlength=last + 1)

    spectrum = np.fft.rfft(histogram, 2 * half_period)
    scores = np.fft.irfft(spectrum * _kernel_spectrum(half_period), 2 * half_period)
    return scores[pad + 1 : pad + _CELLS]


def _exact_performances(ratings, targets):
    wratings = [(1, rating) for rating in ratings]
    cache = {}
    return [get_weighted_rating(wratings, target, cache=cache) for target in targets]


def _is_vectorizable_rating(rating):
    # NumPy scalar types can change the precision of the original arithmetic.
    return type(rating) in (int, float) and -RATING_SEARCH_MAX <= rating <= 2 * RATING_SEARCH_MAX


def _performances(ratings, targets):
    n = len(ratings)
    if n < _MIN_FFT_SIZE or not all(map(_is_vectorizable_rating, ratings)):
        return _exact_performances(ratings, targets)

    # Targets lie in [0.5, n-0.5]. A product above 0.95 puts the sum within
    # -log(0.95) of an endpoint, so the scalar product tests agree with the sum.
    scores = _expected_scores(ratings)
    # Ignore tiny reversals in the tails beyond every possible target.
    np.clip(scores, 0.25, n - 0.25, out=scores)
    if not np.all(scores[:-1] >= scores[1:]):
        return _exact_performances(ratings, targets)

    # Equality advances the left endpoint in get_weighted_rating.
    targets = np.asarray(targets)
    cells = np.searchsorted(-scores, -targets, side="right")
    values = (cells + 0.5) * _STEP

    # Cubic interpolation contributes < 2e-13 per term in exact arithmetic.
    # Allow for FFT roundoff and the original ordered sum on both cell boundaries.
    guard = n * (1e-10 + 4 * n * np.finfo(float).eps)
    edges = np.pad(scores, 1, constant_values=(np.inf, -np.inf))
    near = np.minimum(edges[cells] - targets, targets - edges[cells + 1]) <= guard
    if np.any(near):
        values[near] = _exact_performances(ratings, targets[near].tolist())
    return values.tolist()


def calculate_division_performances(rows):
    """Map each place to its performance from (place, adjusted rating) pairs in standings order."""
    counts = Counter(place for place, _ in rows)
    places = sorted(counts)
    targets = []
    rank = 0
    for place in places:
        size = counts[place]
        targets.append(rank + size / 2)
        rank += size

    ratings = [rating for _, rating in rows]
    return dict(zip(places, _performances(ratings, targets), strict=True))


def _can_vectorize_problem(wratings, solved):
    if len(wratings) < _MIN_VECTOR_SIZE or type(solved) not in (int, float):
        return False
    return all(
        type(weight) in (int, float) and 0 <= weight <= 1 and _is_vectorizable_rating(rating)
        for weight, rating in wratings
    )


def calculate_problem_rating(wratings, solved):
    """Search for one problem's rating given the weighted number of solves."""
    if not _can_vectorize_problem(wratings, solved):
        return get_weighted_rating(wratings, solved)

    n = len(wratings)
    weights, ratings = np.asarray(wratings, dtype=float).T
    factors = 10 ** (-ratings / RATING_SCALE)
    threshold = RATING_PROBABILITY_THRESHOLD
    # Allow for factoring the power and changing the original order of addition.
    guard = n * (1e-12 + 4 * n * np.finfo(float).eps)
    limit = -math.log(threshold) + guard
    left, right = 0, RATING_SEARCH_MAX
    for _ in range(RATING_SEARCH_STEPS):
        middle = (left + right) / 2
        probabilities = 1 / (1 + 10 ** (middle / RATING_SCALE) * factors)

        # Both products are unweighted. Since prod(p) <= exp(-sum(1-p)),
        # only compute them when they could reach the threshold.
        expected = probabilities.sum()
        positive = probabilities.prod() if n - expected <= limit else 0.0
        negative = (1 - probabilities).prod() if expected <= limit else 0.0
        if abs(positive - threshold) <= guard or abs(negative - threshold) <= guard:
            return get_weighted_rating(wratings, solved)
        if positive > threshold:
            left = middle
        elif negative > threshold:
            right = middle
        else:
            total = (weights * probabilities).sum()
            if abs(total - solved) <= guard:
                return get_weighted_rating(wratings, solved)
            if total < solved:
                right = middle
            else:
                left = middle
    return (left + right) / 2
