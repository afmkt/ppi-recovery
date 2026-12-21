"""Night-structure computation — the chart maths shared by the write-time
pipeline and the read-time recovery-structure API.

Implements the rules of ``docs/recovery_status_ui.pdf`` (夜间自主状态), ported
from the offline reference ``docs/recovery_v06.py`` (``state_episodes`` /
``build_state_episode``) and adapted to ``WindowMetric`` rows:

* LF/HF 9-point centred median smoothing (§02): non-finite values (``None`` /
  NaN / ±inf) count as missing, positions of missing rows are preserved, and a
  position is smoothed only when its neighbourhood holds at least 3 finite
  values (edge windows may use a shortened neighbourhood).
* Segment merging of the per-minute labels (§03 合并与定位): invalid rows are
  dropped first; Δ is the median gap between adjacent *valid* centres (minutes)
  with a 1-minute fallback; a state change or a centre gap strictly greater
  than 1.8 × Δ starts a new segment; each edge extends Δ/2 beyond the first /
  last centre of its segment.

The write side (:func:`newboom.compute.window_metrics_for_device`) uses the
kernel to persist ``WindowMetric.state``; the read side
(:mod:`newboom.boom.recovery_structure`) re-derives smoothed values and
segments per request. Both import from here, so the persisted labels and the
served curve can never drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise
from typing import Sequence

import numpy as np

from newboom.model import WindowState

# §02: 9-point centred median, at least 3 finite neighbours per position.
LF_HF_SMOOTH_KERNEL = 9
LF_HF_SMOOTH_MIN_VALID = 3
# §03: a centre gap strictly greater than 1.8 × Δ starts a new segment.
GAP_BREAK_FACTOR = 1.8
# §03: fallback step (minutes) when no usable positive gap exists.
FALLBACK_STEP_MIN = 1.0


def smooth_lf_hf_median(lf_hf: Sequence[float | None]) -> np.ndarray:
    """Centred rolling median of the raw LF/HF series (PDF §02).

    Returns one value per input position (NaN where the neighbourhood holds
    fewer than :data:`LF_HF_SMOOTH_MIN_VALID` finite values). ``None`` and
    ±inf are treated as missing — they neither contribute to a median nor
    block a position from being smoothed by its finite neighbours.
    """
    arr = np.array([np.nan if v is None else float(v) for v in lf_hf], dtype=float)
    out = np.full(arr.shape, np.nan)
    half = LF_HF_SMOOTH_KERNEL // 2
    for i in range(arr.size):
        window = arr[max(0, i - half) : min(arr.size, i + half + 1)]
        finite = window[np.isfinite(window)]
        if finite.size >= LF_HF_SMOOTH_MIN_VALID:
            out[i] = float(np.median(finite))
    return out


@dataclass(frozen=True)
class StateSegment:
    """One merged run of equal per-minute states (PDF §03).

    Times are minutes from the night's recording start. ``[start_min, end_min)``
    is half-open: adjacent segments tile the axis without gaps or overlaps, so
    a click exactly on a boundary belongs to the next segment.
    """

    state: WindowState
    start_min: float
    end_min: float
    duration_min: float
    window_count: int
    lf_hf_median: float | None


def merge_state_segments(
    centre_min: Sequence[float],
    states: Sequence[WindowState],
    lf_hf_smooth: Sequence[float],
) -> tuple[list[StateSegment], float | None]:
    """Merge per-window state labels into colour-band segments (PDF §03).

    Invalid (unclassified) windows are dropped before anything else. Δ is the
    median gap between adjacent valid centres, falling back to
    :data:`FALLBACK_STEP_MIN` when no usable positive gap exists. Returns the
    segments (chronological) and the step Δ actually used — ``None`` when the
    night holds no valid window at all.
    """
    rows: list[tuple[float, WindowState, float | None]] = []
    for c, s, v in zip(centre_min, states, lf_hf_smooth):
        if s is None or s == WindowState.INVALID:
            continue  # 先剔除平滑后无效的行
        cf = float(c)
        if not np.isfinite(cf):
            continue
        rows.append((cf, s, float(v) if v is not None and np.isfinite(v) else None))
    if not rows:
        return [], None

    diffs = [b[0] - a[0] for a, b in pairwise(rows)]
    step = float(np.median(diffs)) if diffs else FALLBACK_STEP_MIN
    if not np.isfinite(step) or step <= 0:
        step = FALLBACK_STEP_MIN

    segments: list[StateSegment] = []
    start = 0
    for i in range(1, len(rows) + 1):
        if i == len(rows):
            broken = True  # end of the night closes the running segment
        else:
            prev, cur = rows[i - 1], rows[i]
            broken = cur[1] != prev[1] or (cur[0] - prev[0]) > GAP_BREAK_FACTOR * step
        if not broken:
            continue
        block = rows[start:i]
        centres = [c for c, _, _ in block]
        smooths = [v for _, _, v in block if v is not None]
        segments.append(
            StateSegment(
                state=block[0][1],
                start_min=centres[0] - step / 2.0,
                end_min=centres[-1] + step / 2.0,
                duration_min=len(block) * step,
                window_count=len(block),
                lf_hf_median=float(np.median(smooths)) if smooths else None,
            )
        )
        start = i
    return segments, step