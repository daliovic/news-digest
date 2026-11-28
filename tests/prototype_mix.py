"""Reference for the mix test: the gain curve of the approved prototype, copied without changes.

Source: news-digest-radio-prototype/src/mix_radio.py (Daly's approved recipe, 2026-11-28), the lines from
"voice activity per 10 ms frame" to the one-pole smoothing. Only the wrapping function is new: it takes the
loaded voice instead of reading files, and returns the per-frame target and gain. Do not change the body: the
test compares news_digest/radio/mix.py against it.
"""

import numpy as np

SR, FPS = 48000, 100  # audio rate, gain frames per second
INTRO, OUTRO_FULL, OUTRO_FADE = 5.0, 4.0, 3.0
FULL_DB, UNDER_DB, PAUSE_DB, BREAK_DB = 0.0, -20.0, -11.0, -4.0
BREAK_MIN = 1.5  # pauses this long are section breaks: music comes up almost to full
MIN_PAUSE, LOOKAHEAD, HOLD = 0.5, 0.15, 0.10  # seconds
ATTACK, RELEASE = 0.08, 0.30  # time constants: duck down fast, rise slowly


def prototype_gain(voice):
    v0 = int(INTRO * SR)
    total = v0 + len(voice) + int((OUTRO_FULL + OUTRO_FADE) * SR)

    # voice activity per 10 ms frame, on the full timeline
    hop = SR // FPS
    vt = np.zeros(total, dtype=np.float32)
    vt[v0:v0 + len(voice)] = voice
    frames = len(vt) // hop
    rms = np.sqrt(np.mean(vt[: frames * hop].reshape(frames, hop) ** 2, axis=1))
    active = rms > 0.1 * np.percentile(rms[rms > 0], 95)
    idx = np.flatnonzero(active)
    first, last = idx[0], idx[-1]
    # close gaps shorter than MIN_PAUSE (pauses between words do not count)
    gap = 0
    for i in range(first, last + 1):
        if active[i]:
            if 0 < gap < MIN_PAUSE * FPS:
                active[i - gap:i] = True
            gap = 0
        else:
            gap += 1
    # look ahead (duck before the voice returns) and hold a little after it stops
    act = active.copy()
    for k in range(1, int(LOOKAHEAD * FPS) + 1):
        act[:-k] |= active[k:]
    for k in range(1, int(HOLD * FPS) + 1):
        act[k:] |= active[:-k]

    target = np.where(act, UNDER_DB, PAUSE_DB)
    run = 0
    for i in range(first, last + 2):  # long silent runs inside the voice -> BREAK_DB
        if i <= last and not act[i]:
            run += 1
            continue
        if run >= BREAK_MIN * FPS:
            target[i - run:i] = BREAK_DB
        run = 0
    target[: first] = FULL_DB  # intro
    target[last + int(HOLD * FPS) + 1:] = FULL_DB  # after the last word
    gain_db = np.empty(frames)
    g = FULL_DB
    a, r = np.exp(-1 / (ATTACK * FPS)), np.exp(-1 / (RELEASE * FPS))
    for i in range(frames):  # one-pole smoothing: fast going down, slow going up
        c = a if target[i] < g else r
        g = c * g + (1 - c) * target[i]
        gain_db[i] = g
    return target, gain_db
