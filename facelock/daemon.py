"""facelockd: owns the camera and the face data; answers pam_face.

Protocol on the root-only Unix socket, one line per message:
  client: AUTH <user>
  daemon: MSG <text>              (pam_face shows it as PAM info; the lock
                                   screen extension reads "facelock:*" ones)
  daemon: OK | FAIL <why> | UNAVAIL <why>

  client: CONFIRM <user> <service>  (pam_face.so confirm, after pam_fprintd
                                     succeeded in that PAM service)
  daemon: OK                        (answered at once; the face frames seen
                                     just before are then judged, confirm.py)

The control socket (/run/facelock/control, anyone may write) takes one word:
  STOP  ends the running scan (Esc on the lock screen)
  WARM  loads the face models now: the screen is locking or blanking, or the
        login screen appeared (see Models)
"""
import gc
import logging
import os
import pwd
import select
import socket
import struct
import subprocess
import sys
import threading
import time

from . import camera, config, confirm, history, scan, store
from .engine import Engine

log = logging.getLogger("facelockd")


GALLERY_LOCK = threading.Lock()  # one writer of the face data at a time


class Lockouts:
    """Failed attempts per user, in two stages. The first max_failures failed
    tries pause face unlock for pause_seconds (someone else may have tried:
    the owner shouldn't be locked out of face unlock for long). If the next
    max_failures tries fail too, it pauses until the user's desktop is seen
    unlocked (password or fingerprint worked). A face unlock clears it all.

    (facelock 1.0.x also learned "near misses" once the desktop was unlocked.
    That was removed: it couldn't tell who unlocked, and so learned a
    look-alike's face after the look-alike unlocked by face.)"""

    def __init__(self, start_watcher=True):
        self.failures = {}
        self.strikes = {}   # times max_failures was reached since the last unlock
        self.until = {}     # end of a timed pause (monotonic)
        self.lock = threading.Lock()
        if start_watcher:
            threading.Thread(target=self._watch, daemon=True).start()

    def state(self, user, cfg):
        """(failed tries so far, None if face unlock may run, else the
        seconds left of a timed pause, or 0 for "until another unlock")."""
        with self.lock:
            failures = self.failures.get(user, 0)
            if failures < cfg.max_failures:
                return failures, None
            if self.strikes.get(user, 0) >= 2:
                return failures, 0
            left = self.until.get(user, 0) - time.monotonic()
            if left > 0:
                return failures, max(1, round(left))
            # the timed pause is over: three more tries
            self.failures[user] = 0
            return 0, None

    def add(self, user, n, cfg):
        with self.lock:
            before = self.failures.get(user, 0)
            total = before + n
            self.failures[user] = total
            if before < cfg.max_failures <= total:
                self.strikes[user] = self.strikes.get(user, 0) + 1
                self.until[user] = time.monotonic() + cfg.pause_seconds
            return total

    def clear(self, user):
        with self.lock:
            self.failures.pop(user, None)
            self.strikes.pop(user, None)
            self.until.pop(user, None)

    def _watch(self):
        while True:
            time.sleep(3)
            with self.lock:
                users = [u for u in set(self.failures) | set(self.strikes)
                         if self.failures.get(u) or self.strikes.get(u)]
            for user in users:
                if desktop_unlocked(user):
                    log.info("%s unlocked another way; face unlock allowed again", user)
                    self.clear(user)


def desktop_unlocked(user):
    """True if the user has an active, unlocked graphical session."""
    try:
        uid = pwd.getpwnam(user).pw_uid
        out = subprocess.run(["loginctl", "list-sessions", "--no-legend"],
                             capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 2 or parts[1] != str(uid):
                continue
            props = subprocess.run(
                ["loginctl", "show-session", parts[0], "-p", "Active", "-p", "LockedHint",
                 "-p", "Class", "-p", "Type"], capture_output=True, text=True, timeout=5).stdout
            p = dict(l.split("=", 1) for l in props.splitlines() if "=" in l)
            if (p.get("Active") == "yes" and p.get("LockedHint") == "no" and p.get("Class") == "user"
                    and p.get("Type") in ("wayland", "x11")):
                return True
    except (KeyError, OSError, subprocess.SubprocessError):
        pass
    return False


def desktop_in_use():
    """True if someone is working at an unlocked desktop: the active
    graphical session belongs to a user and isn't locked. False on the login
    screen, the lock screen and the user switcher (a scan may come any
    moment), and when logind can't be asked."""
    try:
        out = subprocess.run(["loginctl", "list-sessions", "--no-legend"],
                             capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            parts = line.split()
            if not parts:
                continue
            props = subprocess.run(
                ["loginctl", "show-session", parts[0], "-p", "Active", "-p", "LockedHint",
                 "-p", "Class", "-p", "Type"], capture_output=True, text=True, timeout=5).stdout
            p = dict(l.split("=", 1) for l in props.splitlines() if "=" in l)
            if p.get("Active") == "yes" and p.get("Type") in ("wayland", "x11"):
                if p.get("Class") != "user" or p.get("LockedHint") != "no":
                    return False
                return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def malloc_trim():
    """Hand freed heap memory back to the system (glibc keeps it otherwise:
    without this the process stays at ~1.4 GB after the models are freed)."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


class Models:
    """The face models, loaded only while a scan may come.

    Loaded they take ~0.66 GB of memory and ~0.6 s to load, about a whole
    unlock (~0.5 s), so they are loaded ahead of time: when facelockd starts
    (it starts before the login screen), and when the lock screen extension
    says the screen is locking or blanking ("WARM" on the control socket). A
    scan that finds them unloaded loads them itself (that unlock is ~1 s
    slower). They are freed once nothing has used them for unload_after
    seconds while someone works at an unlocked desktop; unload_after = 0
    keeps them loaded.

    Only when the models are in memory changes here: every scan runs the same
    models with the same checks."""

    CHECK_EVERY = 10

    def __init__(self, factory=Engine, in_use=desktop_in_use, trim=malloc_trim, clock=time.monotonic):
        self._factory, self._in_use, self._trim, self._clock = factory, in_use, trim, clock
        self._engine = None
        self._users = 0
        self._last = clock()
        self._lock = threading.Lock()
        self._warming = False

    @property
    def loaded(self):
        return self._engine is not None

    def _load(self, why):
        # caller holds self._lock
        if self._engine is None:
            t = time.monotonic()
            self._engine = self._factory()
            log.info("face models loaded in %.2f s (%s)", time.monotonic() - t, why)
        self._last = self._clock()
        return self._engine

    def warm(self, why):
        """Load in the background (returns at once)."""
        self._last = self._clock()
        if self._engine is not None or self._warming:
            return
        self._warming = True

        def run():
            try:
                with self._lock:
                    self._load(why)
            except Exception:  # noqa: BLE001 - a scan will try again and report it
                log.exception("loading the face models failed")
            finally:
                self._warming = False
        threading.Thread(target=run, daemon=True).start()

    def acquire(self, why="scan"):
        """The engine for one scan; call release() after it. Never unloaded
        in between."""
        with self._lock:
            engine = self._load(why)
            self._users += 1
            return engine

    def release(self):
        with self._lock:
            self._users -= 1
            self._last = self._clock()

    def maybe_unload(self, unload_after):
        """Free the models if they've been unused for unload_after seconds and
        the desktop is in use. True if they were freed."""
        if (self._engine is None or self._users or unload_after <= 0
                or self._clock() - self._last < unload_after):
            return False
        if not self._in_use():   # login, lock or switch-user screen: keep them
            return False
        with self._lock:
            if self._engine is None or self._users or self._clock() - self._last < unload_after:
                return False
            self._engine = None
        gc.collect()
        self._trim()
        log.info("face models unloaded (unused for %d s, desktop unlocked)", unload_after)
        return True



RELAY_UNIT = "facelock-relay-refresh.service"
RELAY_RETRY = 300   # seconds between tries while an app is using the camera


def refresh_relay():
    """Start facelock-relay-refresh (restarts an idle v4l2-relayd camera
    relay to give back its memory). True when done or not possible here,
    False when the camera was in use (try later)."""
    try:
        r = subprocess.run(["systemctl", "start", RELAY_UNIT], capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            log.info("camera relay not refreshed: %s", (r.stderr or r.stdout).strip()[:200])
            return True
        st = subprocess.run(["systemctl", "show", RELAY_UNIT, "-p", "ExecMainStatus", "--value"],
                            capture_output=True, text=True, timeout=10).stdout.strip()
        return st != "75"
    except (OSError, subprocess.SubprocessError) as e:
        log.info("camera relay not refreshed: %s", e)
        return True


def peer_uid(conn):
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


class Daemon:
    def __init__(self):
        self.models = Models()
        self.camera_lock = threading.Lock()
        self.lockouts = Lockouts()
        self.stop = threading.Event()   # Esc on the lock screen: end the scan now
        self.recent = {}                # user -> frames of their latest scan (confirm.py)

    def _memory_watch(self, refresh=refresh_relay, sleep=time.sleep, rounds=None):
        """Free the face models when they've been idle at an unlocked desktop
        (Models.maybe_unload); then restart the camera relay too, once no app
        is using the camera (refresh_relay)."""
        pending, tried = False, -1e9
        while rounds is None or rounds > 0:
            if rounds is not None:
                rounds -= 1
            sleep(Models.CHECK_EVERY)
            try:
                cfg = config.load()
                if self.models.loaded:
                    pending = False   # a scan may come: leave the camera alone
                    if self.models.maybe_unload(cfg.unload_after):
                        pending, tried = cfg.refresh_relay, -1e9
                if pending and time.monotonic() - tried >= RELAY_RETRY:
                    tried = time.monotonic()
                    pending = not refresh()
            except Exception:  # noqa: BLE001 - never take the service down
                log.exception("freeing memory failed")

    def _control(self, path):
        """A second socket anyone may use, for one thing only: "STOP" ends
        the running scan (the lock screen sends it when you press Esc)."""
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        os.chmod(path, 0o666)
        srv.listen(4)
        while True:
            conn, _ = srv.accept()
            with conn:
                try:
                    conn.settimeout(2)
                    msg = conn.recv(16).strip()
                    if msg == b"STOP":
                        self.stop.set()
                        conn.sendall(b"OK\n")
                    elif msg == b"WARM":
                        # the screen is locking or blanking, or the login
                        # screen appeared: a scan may come soon
                        self.models.warm("screen locked")
                        conn.sendall(b"OK\n")
                except OSError:
                    pass

    def serve(self, path=config.SOCKET_PATH):
        os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        srv.bind(path)
        os.umask(old)
        srv.listen(4)
        threading.Thread(target=self._control, args=(os.path.join(os.path.dirname(path), "control"),),
                         daemon=True).start()
        # facelockd starts before the login screen: load the models for it
        self.models.warm("service start")
        threading.Thread(target=self._memory_watch, daemon=True).start()
        log.info("listening on %s (cameras: %s)", path,
                 ", ".join(f"{p} {c}" for p, c in camera.candidates()) or "none")
        while True:
            conn, _ = srv.accept()
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        with conn:
            try:
                if peer_uid(conn) not in (0, os.getuid()):
                    conn.sendall(b"UNAVAIL not allowed\n")
                    return
                conn.settimeout(5)
                line = conn.makefile("rb").readline(256).decode(errors="replace").strip()
                conn.settimeout(None)
                cmd, _, arg = line.partition(" ")
                if cmd == "AUTH":
                    try:
                        self._auth(conn, arg.strip())
                    except Exception as e:  # noqa: BLE001 - log it, never crash the service
                        log.exception("scan failed")
                        history.record("error", user=arg.strip()[:64], error=f"{type(e).__name__}: {e}"[:300])
                        try:
                            conn.sendall(b"UNAVAIL internal error\n")
                        except OSError:
                            pass
                elif cmd == "CONFIRM":
                    at = time.monotonic()
                    user, _, service = arg.strip().partition(" ")
                    conn.sendall(b"OK\n")
                    try:
                        self._confirm(user, service.strip(), at)
                    except Exception as e:  # noqa: BLE001 - learning must never take the service down
                        log.exception("fingerprint learning failed")
                        history.record("error", user=user[:64], error=f"confirm: {type(e).__name__}: {e}"[:300])
                elif cmd == "PING":
                    conn.sendall(b"OK\n")
                else:
                    conn.sendall(b"UNAVAIL unknown command\n")
            except (OSError, ValueError) as e:
                log.debug("client error: %s", e)

    def _auth(self, conn, user):
        def send(line):
            conn.sendall(line.encode() + b"\n")

        def emit(signal):
            try:
                send(f"MSG facelock:{signal}")
            except OSError:
                pass

        def alive():
            if self.stop.is_set():
                return False
            # the PAM side closes the socket when the lock screen cancels
            r, _, _ = select.select([conn], [], [], 0)
            if not r:
                return True
            try:
                return conn.recv(1, socket.MSG_PEEK) != b""
            except OSError:
                return False

        if not store.valid_user(user):
            send("UNAVAIL bad user")
            return
        gallery = store.Gallery(user)
        if not gallery.enrolled_any:
            send("UNAVAIL no face enrolled")
            return
        if not gallery.strong_enrolled:
            # enrolled before the two-model check: never unlock on SFace alone
            emit("failed:reenroll")
            send("UNAVAIL face enrolled before facelock 1.2; enrol again: sudo facelock enroll")
            return
        cfg = config.load()
        failures, paused = self.lockouts.state(user, cfg)
        if paused is not None:
            emit(f"paused:{paused}")
            send("UNAVAIL face unlock paused after failed attempts"
                 + (f" ({paused} s left)" if paused else " (until fingerprint or password)"))
            return
        if scan.lid_closed():
            # the camera only sees the keyboard (the laptop woke with its lid
            # shut, or an external screen is in use): no scan, no light
            log.info("auth %s: lid closed, no scan", user)
            history.record("scan", user=user, result="lid", best=-1, seconds=0)
            send("UNAVAIL lid closed")
            return
        if not self.camera_lock.acquire(timeout=3):
            send("UNAVAIL camera busy")
            return
        self.stop.clear()
        seen = self.recent[user] = []
        try:
            engine = self.models.acquire()
            try:
                res = scan.run(engine, cfg, gallery, emit, alive,
                               failures_left=cfg.max_failures - failures, seen=seen)
            finally:
                self.models.release()
        finally:
            self.camera_lock.release()
        if self.stop.is_set() and not res.ok:
            res.reason = "stopped"
            self.stop.clear()
        total = self.lockouts.add(user, res.failures, cfg)
        learned = False
        if res.ok:
            self.lockouts.clear(user)
            if res.median_strong is not None and res.group is not None:
                with GALLERY_LOCK:
                    store.record_unlock(user, res.median_strong, res.group, res.group_bar)
            if res.learn_strong is not None and (cfg.liveness != "blink" or res.blinked):
                with GALLERY_LOCK:
                    gallery.learn(res.learn_vec, res.learn_strong, cfg.max_learned)
                learned = True
            if "face" in confirm.sources_wanted(cfg):
                try:
                    self._keep_candidate(user, gallery, cfg, seen, time.monotonic(), "face")
                except Exception:  # noqa: BLE001 - learning must never fail an unlock
                    log.exception("learning from the face unlock failed")
        cause = None if res.ok else scan.no_face_cause(res, cfg.min_face_px)
        log.info("auth %s: %s best=%.3f strong_median=%s group=%s bar=%s strong_best=%.3f failures=%d/%d first_face=%s "
                 "elapsed=%ss luma=%s dark=%s blink=%s learned=%s other=%s spoof=%s frames=%d faces=%d small=%d "
                 "edge=%d max_face=%s%s live=%s scores=%s strong=%s",
                 user, res.reason, res.best, res.median_strong, res.group, res.group_bar, res.best_strong,
                 total if not res.ok else 0, cfg.max_failures,
                 res.first_face_s and round(res.first_face_s, 2), res.elapsed, res.luma, res.dark,
                 res.blinked, learned, res.other_seen, res.spoof_seen, res.frames, res.faces, res.small_faces,
                 res.edge_faces, res.max_face_px, f" cause={cause!r}" if cause else "", res.live_scores[:12],
                 res.scores[:12], res.strong_scores[:12])
        history.record("scan", user=user, result=res.reason.split(":")[0], best=round(res.best, 3),
                       strong=res.median_strong if res.ok else round(res.best_strong, 3),
                       seconds=res.elapsed, first_face=res.first_face_s and round(res.first_face_s, 2),
                       failed=res.failures, dark=res.dark, blink=res.blinked, learned=learned,
                       blink_frames=res.blink_frames, blink_peak=res.blink_peak, other=res.other_seen,
                       spoof=res.spoof_seen, live=res.median_live if res.ok else
                       (round(max(res.live_scores), 3) if res.live_scores else None),
                       brightness=res.luma, frames=res.frames, faces=res.faces, small_faces=res.small_faces,
                       edge_faces=res.edge_faces, max_face=res.max_face_px,
                       **({"no_face": cause} if cause else {}),
                       **({"camera_error": res.reason} if res.reason.startswith("camera") else {}))
        try:
            if res.ok:
                emit("matched")
                send("OK")
            elif res.reason in ("cancelled", "stopped"):
                emit(f"failed:{res.reason}")
                send(f"FAIL {res.reason}")
            else:
                if total >= cfg.max_failures:
                    _, paused = self.lockouts.state(user, cfg)
                    emit(f"paused:{paused if paused is not None else 0}")
                else:
                    emit(f"failed:{res.reason}")
                send(f"FAIL {res.reason}")
        except OSError:
            pass


    def _confirm(self, user, service, at):
        """The user's fingerprint or password unlocked (at: monotonic time).
        The lock screen is cancelling the face scan now: let it end, then
        judge the face frames from just before (confirm.candidate) and keep
        them as a candidate, learned once enough sittings agree
        (confirm.record)."""
        source = ("fingerprint" if "fingerprint" in service
                  else "password" if service in ("gdm-password", "gdm-autologin-password") else None)
        if not store.valid_user(user) or source is None:
            log.info("confirm ignored: user %r, PAM service %r", user[:64], service[:64])
            return
        # the owner proved who they are: no pause for face unlock
        self.lockouts.clear(user)
        cfg = config.load()
        if source not in confirm.sources_wanted(cfg):
            return
        if self.camera_lock.acquire(timeout=5):
            self.camera_lock.release()
        frames = list(self.recent.get(user) or [])
        gallery = store.Gallery(user)
        if not gallery.strong_enrolled:
            return
        self._keep_candidate(user, gallery, cfg, frames, at, source)

    def _keep_candidate(self, user, gallery, cfg, frames, at, source):
        sample, why = confirm.candidate(frames, cfg, at)
        if sample is None:
            log.info("%s unlock for %s: face not kept (%s)", source, user, why)
            history.record("confirm", user=user, source=source, result="skipped", why=why)
            return
        with GALLERY_LOCK:
            learned, agreeing, closest, note = confirm.record(gallery, sample, cfg, source=source)
        if not agreeing:
            log.info("%s unlock for %s: face not kept (%s)", source, user, note)
            history.record("confirm", user=user, source=source, result="skipped", why=note)
            return
        if note:
            log.info("%s unlock for %s: %s", source, user, note)
        log.info("%s unlock for %s: face kept as a candidate (AuraFace %.3f, SFace %.3f, %d frames); "
                 "%d agreeing sittings of %d needed (closest earlier sitting %s, needs %.2f), %d learned now",
                 source, user, sample["strong"], sample["sface"], sample["frames"], agreeing,
                 confirm.CONFIRM_NEED, closest, confirm.CONFIRM_AGREE, learned)
        history.record("confirm", user=user, source=source, result="learned" if learned else "candidate",
                       strong=sample["strong"], best=sample["sface"], agreeing=agreeing, learned=learned,
                       closest=closest, **({"note": note} if note else {}))


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    Daemon().serve()


if __name__ == "__main__":
    main()
