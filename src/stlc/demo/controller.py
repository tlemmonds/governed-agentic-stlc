"""Demo controller: the ONLY code allowed to touch the AUT bug-control API.

``demo run --bugs <preset>`` holds an exclusive lock for the whole sequence, refuses to start
if flags it did not set are on (decision D4, unless ``--force``), then: reset -> clear ->
preset -> verify -> warm-up -> pipeline -> ALWAYS clear. The preset name reaches the run only
as presenter metadata (``aut_bug_preset``); the graph never sees it.
"""

from __future__ import annotations

import ctypes
import json
import os
import socket
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from stlc.aut.client import AutClient
from stlc.config import REPO_ROOT

LOCK_PATH = REPO_ROOT / "runs" / ".demo.lock"
FLAGS_STATE_PATH = REPO_ROOT / "runs" / ".demo_flags.json"
STALE_AFTER_S = 2 * 3600


class ControllerError(RuntimeError):
    pass


class PresetDrift(ControllerError):
    """The AUT's flags at the end of a run differ from the preset applied at its start."""


class LockHeld(ControllerError):
    pass


class ForeignFlags(ControllerError):
    pass


class BugControl:
    """Client for the AUT's runtime bug-injection admin API."""

    def __init__(self, base_url: str, transport: httpx.BaseTransport | None = None):
        self.http = httpx.Client(base_url=base_url.rstrip("/"), timeout=30, transport=transport)

    def _post(self, path: str, body: Any = None) -> dict:
        resp = self.http.post(path, json=body)
        if resp.status_code != 200:
            raise ControllerError(f"bug API {path} -> {resp.status_code}: {resp.text[:200]}")
        return resp.json()

    def list(self) -> dict[str, Any]:
        resp = self.http.get("/api/admin/bugs")
        if resp.status_code == 404:
            raise ControllerError("bug injection is not enabled on this AUT (404)")
        resp.raise_for_status()
        return resp.json()

    def enabled(self) -> set[str]:
        return {b["id"] for b in self.list()["bugs"] if b["enabled"]}

    def presets(self) -> dict[str, list[str]]:
        return self.list()["presets"]

    def set_preset(self, name: str) -> dict:
        return self._post(f"/api/admin/bugs/preset/{name}")

    def clear(self) -> dict:
        return self._post("/api/admin/bugs/clear")

    def close(self) -> None:
        self.http.close()


# --- single-run lock ---------------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFO
        if not handle:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class RunLock:
    """Exclusive, stale-aware lock file (pid, host, timestamp). Released on every exit path."""

    def __init__(self, path: Path = LOCK_PATH, stale_after_s: int = STALE_AFTER_S):
        self.path, self.stale_after_s, self.held = Path(path), stale_after_s, False
        self.token = uuid.uuid4().hex

    def _is_stale(self) -> bool:
        try:
            info = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            return True
        same_host = info.get("host") == socket.gethostname()
        too_old = time.time() - info.get("epoch", 0) > self.stale_after_s
        return too_old or (same_host and not _pid_alive(int(info.get("pid", 0))))

    def holder(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._is_stale():
                    self.path.unlink(missing_ok=True)
                    continue
                h = self.holder()
                raise LockHeld(
                    f"another demo run holds the AUT (pid {h.get('pid')} on {h.get('host')} "
                    f"since {h.get('started')}); AUT flag state is global, so runs cannot overlap"
                ) from None
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "pid": os.getpid(),
                        "token": self.token,
                        "host": socket.gethostname(),
                        "epoch": time.time(),
                        "started": datetime.now(UTC).isoformat(timespec="seconds"),
                    },
                    fh,
                )
            self.held = True
            return
        raise LockHeld("could not acquire the demo lock")

    def release(self) -> None:
        # Delete the lock only while it is still ours: if it was removed and re-taken by a
        # newer run meanwhile, deleting it would let a third run overlap that one.
        if self.held:
            if self.holder().get("token") == self.token:
                self.path.unlink(missing_ok=True)
            self.held = False

    def __enter__(self) -> RunLock:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


# --- the controlled sequence -------------------------------------------------------------------


def _remembered_flags(path: Path) -> set[str]:
    try:
        return set(json.loads(path.read_text("utf-8"))["flags"])
    except (OSError, ValueError, KeyError):
        return set()


def controlled_run(
    base_url: str,
    preset: str,
    run: Callable[[], Any],
    *,
    force: bool = False,
    log: Callable[[str], None] = print,
    transport: httpx.BaseTransport | None = None,
    lock_path: Path = LOCK_PATH,
    state_path: Path = FLAGS_STATE_PATH,
) -> Any:
    """Apply ``preset`` to the AUT, call ``run()``, and always clear the flags afterwards."""
    with RunLock(lock_path):
        aut = AutClient(base_url, transport=transport)
        bugs = BugControl(base_url, transport=transport)
        try:
            log(f"warming up {base_url} ...")
            log(f"healthy after {aut.warm_up()}s")
            presets = bugs.presets()
            if preset not in presets:
                raise ControllerError(f"unknown preset {preset!r}; AUT offers {sorted(presets)}")
            on = bugs.enabled()
            ours = _remembered_flags(state_path)
            foreign = on - ours
            if foreign and not force:
                raise ForeignFlags(
                    f"flags {sorted(foreign)} are on and were not set by this controller; "
                    "something else may be using the AUT. Re-run with --force to clear them."
                )
            aut.reset()
            bugs.clear()
            bugs.set_preset(preset)
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps({"flags": sorted(presets[preset])}), encoding="utf-8")
            active = bugs.enabled()
            if active != set(presets[preset]):
                raise ControllerError(f"preset {preset} not applied: AUT reports {sorted(active)}")
            aut.warm_up()
            log(f"preset {preset!r} active ({', '.join(sorted(active)) or 'no flags'})")
            result = run()
            after = bugs.enabled()
            if after != active:
                # AUT flag state is global: something changed it while we ran, so the evidence
                # does not belong to this preset. Fail loudly; the caller records nothing.
                raise PresetDrift(
                    f"AUT flags changed during the run: preset {preset!r} expected "
                    f"{sorted(active)}, found {sorted(after)} afterwards; evidence discarded"
                )
            return result
        finally:
            try:
                bugs.clear()
                if not bugs.enabled():
                    state_path.unlink(missing_ok=True)
                    log("bug flags cleared")
                else:
                    log("WARNING: flags still on after clear; state file kept for the next run")
            except Exception as exc:  # noqa: BLE001 - report, never mask the run's own error
                log(f"WARNING: could not clear bug flags: {exc}")
            aut.close()
            bugs.close()
