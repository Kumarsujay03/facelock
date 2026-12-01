"""Learning from unlocks: fingerprint, password and face.

The face unlock's own learning only takes frames that already match the
enrolment very closely (learn_strong, 0.75). When the owner's look drifts
(hair, beard, a new seat or angle) the scores sink below that, so nothing is
learned again and face unlock slowly stops working: the 1.4.0 logs show an
owner at 0.60-0.68 against a 0.679 bar with nothing learned for days.

A fingerprint or password unlock says the owner was at the laptop. The face
the camera saw just before it is probably theirs, but not certainly: someone
else may be in front of the screen while the owner reaches over to the
sensor or keyboard. facelock 1.0.x learned "near misses" after any unlock
and so learned a look-alike brother's face (his own face unlock confirmed
it). So:

1. The unlock is reported by pam_face.so confirm, which runs only after the
   fingerprint (pam_fprintd) or the password (common-auth) succeeded.
2. The face is the latest USED checked frames of the face scan, from at most
   confirm_window seconds before the unlock (a password takes a while to
   type, and the camera may have stopped by then) up to AFTER seconds after
   it. There must be at least CONFIRM_FRAMES: one live person (no photo),
   never closer to an 'other' (add-other), close to the enrolment on both
   models (AuraFace median >= confirm_min, never below CONFIRM_FLOOR; SFace
   median >= the SFace floor).
3. Such a frame set is only a candidate. Face unlocks are candidates too.
   Candidates are learned only once CONFIRM_NEED of them, from sittings at
   least CONFIRM_SPREAD apart, all agree with each other (every pair at
   CONFIRM_AGREE), and at least one of them came from a fingerprint or
   password unlock. A look-alike's own face unlocks never agree with the
   owner's confirmed face, so they can't teach it his face; a visitor sitting
   in front of the camera three separate times while the owner unlocks
   another way, every time, is not something that happens by accident.
4. Learned samples go to the same capped learned set as before, which only
   raises the score of a face already close to the enrolment
   (strong_learned_floor), and `facelock forget-learned` removes them.
"""
import time

import numpy as np

from .engine import similarity

CONFIRM_FRAMES = 4         # checked frames the candidate needs
CONFIRM_FLOOR = 0.55       # AuraFace median vs the enrolment; confirm_min can only raise it
CONFIRM_SFACE = 0.58       # SFace median vs the enrolment (scan.SFACE_FLOOR)
CONFIRM_SAME = 0.55        # every pair of a candidate's frames: one person
SAME_SHARE = 0.6           # ...after dropping a few odd ones out: most of them
# every pair of candidates that are learned together. The brother's frames
# reached ~0.60 against the owner's whole enrolment (mean of its 3 best
# samples), so one of his samples against one of the owner's is lower; the
# owner's own candidates on other days agreed at 0.66-0.75 (2026-11-07..11).
CONFIRM_AGREE = 0.65
CONFIRM_NEED = 3           # candidates (sittings) before any is learned
CONFIRM_SPREAD = 20 * 60   # seconds between those sittings
CONFIRM_KEEP_DAYS = 21     # candidates older than this are forgotten
CONFIRM_MAX = 40           # candidates kept at most
AFTER = 1.0                # frames this long after the unlock still count
USED = 10                  # at most this many of the latest frames
SOURCES = ("fingerprint", "password", "face")
PROOF = ("fingerprint", "password")  # a learned set needs one of these


def candidate(frames, cfg, confirmed_at):
    """frames: the scan's checked frames, dicts with t (monotonic seconds),
    sface and strong (each model's similarity to the enrolment alone, never
    boosted by learned samples), vec, strong_vec, live (None if unscored)
    and other. Returns (sample, None) or (None, why not). sample: dict with
    vec, strong_vec (the frame most like the others) and strong (median)."""
    window = [f for f in frames
              if confirmed_at - cfg.confirm_window <= f["t"] <= confirmed_at + AFTER][-USED:]
    if len(window) < CONFIRM_FRAMES:
        return None, (f"{len(window)} face frames in the {cfg.confirm_window:g} s before the unlock "
                      f"(needs {CONFIRM_FRAMES})")
    if any(f.get("other") for f in window):
        return None, "a face close to an 'other' person was seen"
    group, worst = same_person(np.array([f["strong_vec"] for f in window], np.float32),
                               [f["strong"] for f in window])
    if group is None:
        return None, f"frames disagree ({worst:.2f}): more than one person?"
    window = [window[i] for i in group]
    strong = float(np.median([f["strong"] for f in window]))
    if strong < max(cfg.confirm_min, CONFIRM_FLOOR):
        return None, f"AuraFace {strong:.3f} below {max(cfg.confirm_min, CONFIRM_FLOOR):.2f}"
    sface = float(np.median([f["sface"] for f in window]))
    if sface < CONFIRM_SFACE:
        return None, f"SFace {sface:.3f} below {CONFIRM_SFACE}"
    if cfg.antispoof != "off":
        live = [f["live"] if f.get("live") is not None else 0.0 for f in window]
        if float(np.median(live)) < cfg.spoof_live:
            return None, f"live {float(np.median(live)):.2f}: may be a photo or a screen"
    vecs = np.array([f["strong_vec"] for f in window], np.float32)
    sims = vecs @ vecs.T
    np.fill_diagonal(sims, np.nan)
    medoid = int(np.nanargmax(np.nanmean(sims, axis=1)))
    return dict(vec=np.asarray(window[medoid]["vec"], np.float32), strong_vec=vecs[medoid],
                strong=round(strong, 3), sface=round(sface, 3), frames=len(window)), None


def same_person(vecs, scores):
    """The largest group of frames that all show one person (every pair at
    CONFIRM_SAME), so a few frames of a turning head or motion blur no longer
    throw away the rest. The group must hold CONFIRM_FRAMES and most of the
    frames (SAME_SHARE): frames of two people taking turns in front of the
    camera split into two groups, neither of which is most of them. Among
    equally large groups the one closest to the enrolment wins. Returns
    (indices, None) or (None, the lowest pair similarity)."""
    from itertools import combinations
    n = len(vecs)
    sims = vecs @ vecs.T
    if float(sims.min()) >= CONFIRM_SAME:
        return list(range(n)), None
    need = max(CONFIRM_FRAMES, int(np.ceil(SAME_SHARE * n)))
    ok = sims >= CONFIRM_SAME
    for size in range(n - 1, need - 1, -1):
        groups = [g for g in combinations(range(n), size) if ok[np.ix_(g, g)].all()]
        if groups:
            best = max(groups, key=lambda g: float(np.median([scores[i] for i in g])))
            return list(best), None
    return None, float(sims.min())


def agreeing(strong, at, new, sources=None):
    """Indices of the candidates that can be learned together with candidate
    `new` (itself included): every pair agrees at CONFIRM_AGREE and lies at
    least CONFIRM_SPREAD apart in time. Candidates from a fingerprint or
    password unlock are tried first, then the newest."""
    sources = sources or ["fingerprint"] * len(at)
    chain = [new]
    for i in sorted(range(len(at)), key=lambda i: (sources[i] not in PROOF, -at[i])):
        if i == new:
            continue
        if all(float(strong[i] @ strong[j]) >= CONFIRM_AGREE and abs(at[i] - at[j]) >= CONFIRM_SPREAD
               for j in chain):
            chain.append(i)
    return chain


def record(gallery, sample, cfg, now=None, source="fingerprint"):
    """Add a candidate and learn the agreeing set once it is big enough and
    holds a fingerprint or password candidate. Returns (learned now,
    agreeing candidates including this one, closest earlier candidate from
    another sitting: logged to tune CONFIRM_AGREE, a note or None)."""
    from . import store
    now = time.time() if now is None else now
    weak, strong, entries = store.load_confirmations(gallery.user)
    keep = [i for i, e in enumerate(entries) if now - e["at"] <= CONFIRM_KEEP_DAYS * 86400]
    keep = keep[-(CONFIRM_MAX - 1):]
    weak, strong, entries = weak[keep], strong[keep], [entries[i] for i in keep]
    # the owner refused a face with add-other after it became a candidate
    if len(gallery.others_strong) and similarity(sample["strong_vec"], gallery.others_strong) >= CONFIRM_AGREE:
        return 0, 0, None, "close to an 'other' person"
    # One candidate per sitting (CONFIRM_SPREAD): a face unlock and the
    # fingerprint touched at the same moment saw the same frames, and two
    # unlocks minutes apart are one look; counted twice, the same face was
    # learned twice. The newest frames stand for the sitting. They inherit a
    # fingerprint or password proof only from earlier frames of the sitting
    # that agree with them: a face unlock right after the owner's fingerprint
    # may be someone else's, and then the fingerprint's frames stay.
    src = lambda i: entries[i].get("source", "fingerprint")  # noqa: E731
    same = [i for i, e in enumerate(entries) if abs(now - e["at"]) < CONFIRM_SPREAD]
    agree = [i for i in same if float(strong[i] @ sample["strong_vec"]) >= CONFIRM_AGREE]
    if source not in PROOF and any(src(i) in PROOF for i in same if i not in agree):
        return 0, 0, None, "this sitting's fingerprint or password unlock saw a different face"
    proof = [src(i) for i in agree if src(i) in PROOF]
    if source not in PROOF and proof:
        source = proof[-1]
    done = [i for i in agree if entries[i]["learned"]]
    if done:
        if source in PROOF:
            entries[done[-1]]["source"] = source
        store.save_confirmations(gallery.user, weak, strong, entries)
        return 0, 1, None, "this sitting was learned already"
    stale = [i for i in same if not entries[i]["learned"]]
    if stale:
        keep = [i for i in range(len(entries)) if i not in stale]
        weak, strong, entries = weak[keep], strong[keep], [entries[i] for i in keep]
    weak = np.vstack([weak, sample["vec"][None, :]])
    strong = np.vstack([strong, sample["strong_vec"][None, :]])
    entries.append(dict(at=round(now, 1), strong=sample["strong"], learned=False, source=source))
    sources = [e.get("source", "fingerprint") for e in entries]
    chain = agreeing(strong, [e["at"] for e in entries], len(entries) - 1, sources)
    apart = [float(strong[i] @ strong[-1]) for i, e in enumerate(entries[:-1])
             if abs(now - e["at"]) >= CONFIRM_SPREAD]
    closest = round(max(apart), 3) if apart else None
    learned = 0
    if len(chain) >= CONFIRM_NEED and any(sources[i] in PROOF for i in chain):
        for i in chain:
            if not entries[i]["learned"]:
                gallery.learn(weak[i], strong[i], cfg.max_learned)
                entries[i]["learned"] = True
                learned += 1
    store.save_confirmations(gallery.user, weak, strong, entries)
    return learned, len(chain), closest, ("replaces this sitting's earlier candidate" if stale else None)


def sources_wanted(cfg):
    """The unlock kinds that may teach face unlock (confirm_by)."""
    if not cfg.learn_from_unlocks:
        return set()
    return {s.strip() for s in cfg.confirm_by.replace(",", " ").split()} & set(SOURCES)
