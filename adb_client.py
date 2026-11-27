from __future__ import annotations

import os
import re
import subprocess
import sys
from typing import Callable, List, Optional, Tuple

from models import ChunkRef, DeviceInfo


WIN_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
HITV_PKG = "com.hitv.savita"
HITV_REL_DL = f"Android/data/{HITV_PKG}/files/Download"


def parse_resolved_activity(output: str, pkg_prefix: str = "com.hitv") -> Optional[str]:
    """
    Extract `<pkg>/<activity>` component name from `cmd package resolve-activity --brief <pkg>` stdout.
    """
    for raw_ln in (output or "").splitlines():
        ln = raw_ln.strip()
        if "/" in ln and not ln.startswith(("priority=", "preferredOrder=", "match=", "isDefault=")):
            comp = ln.split()[0]
            if comp.startswith(pkg_prefix) and re.match(r"^[A-Za-z0-9_.]+/[A-Za-z0-9_.$]+$", comp):
                return comp
    return None


class AdbError(RuntimeError):
    """Raised when an ADB operation fails."""


class CancelledError(RuntimeError):
    """Raised when the user cancels a streaming/scanning operation."""


class AdbClient:
    """Read-only ADB wrapper supporting both rooted (su) and non-rooted Android devices."""

    def __init__(self, adb_path: str):
        self.adb_path = adb_path

    def _base_cmd(self, serial: Optional[str] = None) -> List[str]:
        cmd = [self.adb_path]
        if serial:
            cmd.extend(["-s", serial])
        return cmd

    def ensure_server(self) -> None:
        if not self.adb_path or not os.path.isfile(self.adb_path):
            raise AdbError(f"ADB executable not found: {self.adb_path}")
        subprocess.run(
            [self.adb_path, "start-server"],
            capture_output=True,
            timeout=15,
            creationflags=WIN_NO_WINDOW,
        )

    def list_devices(self) -> List[Tuple[str, str, str]]:
        """Return list of (serial, state, model_hint) for attached ADB devices."""
        self.ensure_server()
        res = subprocess.run(
            [self.adb_path, "devices", "-l"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=WIN_NO_WINDOW,
        )
        if res.returncode != 0:
            raise AdbError(res.stderr.strip() or "Failed to list ADB devices.")

        devices: List[Tuple[str, str, str]] = []
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("List of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) >= 2:
                serial = parts[0]
                state = parts[1]
                model = serial
                for tok in parts[2:]:
                    if tok.startswith("model:"):
                        model = tok.split(":", 1)[1].replace("_", " ")
                        break
                devices.append((serial, state, model))
        return devices

    def shell_text(
        self,
        serial: str,
        script: str,
        as_root: bool = False,
        timeout: int = 30,
    ) -> str:
        """Execute a read-only shell command on the device and return UTF-8 stdout."""
        clean_script = script.replace("\r\n", "\n")
        if as_root:
            escaped = clean_script.replace("'", "'\"'\"'")
            remote_cmd = f"su -c '{escaped}'"
        else:
            remote_cmd = clean_script

        res = subprocess.run(
            self._base_cmd(serial) + ["shell", remote_cmd],
            capture_output=True,
            timeout=timeout,
            creationflags=WIN_NO_WINDOW,
        )
        out = res.stdout.decode("utf-8", errors="replace")
        if res.returncode != 0 and not out.strip():
            err = res.stderr.decode("utf-8", errors="replace").strip()
            raise AdbError(err or f"ADB shell exited with code {res.returncode}")
        return out

    def shell_stdin_bytes(
        self,
        serial: str,
        script: str,
        as_root: bool = False,
        timeout: int = 60,
    ) -> bytes:
        """Run a multi-line shell script passed via stdin (`adb shell` or `adb shell su`)."""
        payload = (script.replace("\r\n", "\n") + "\n").encode("utf-8")
        cmd = self._base_cmd(serial) + (["shell", "su"] if as_root else ["shell"])
        res = subprocess.run(
            cmd,
            input=payload,
            capture_output=True,
            timeout=timeout,
            creationflags=WIN_NO_WINDOW,
        )
        if res.returncode != 0 and not res.stdout:
            err = res.stderr.decode("utf-8", errors="replace").strip()
            raise AdbError(err or f"ADB stdin shell failed (code {res.returncode})")
        return res.stdout

    def exec_out_bytes(
        self,
        serial: str,
        command: str,
        as_root: bool = False,
        timeout: int = 60,
    ) -> bytes:
        """
        Stream raw binary output over `adb exec-out` without CRLF corruption.
        Passes command strictly via argv (never stdin, which Windows ADB ignores on exec-out).
        """
        clean = command.replace("\r\n", "\n")
        if as_root:
            escaped = clean.replace("'", "'\"'\"'")
            remote_cmd = f"su -c '{escaped}'"
        else:
            remote_cmd = clean

        res = subprocess.run(
            self._base_cmd(serial) + ["exec-out", remote_cmd],
            capture_output=True,
            timeout=timeout,
            creationflags=WIN_NO_WINDOW,
        )
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", errors="replace").strip()
            raise AdbError(err or f"adb exec-out failed (code {res.returncode})")
        return res.stdout

    def check_root(self, serial: str) -> bool:
        """Return True if Magisk/KernelSU/APatch root (`su -c id`) grants uid=0."""
        try:
            res = subprocess.run(
                self._base_cmd(serial) + ["shell", "su -c id"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=WIN_NO_WINDOW,
            )
            return res.returncode == 0 and "uid=0" in (res.stdout or "")
        except (subprocess.TimeoutExpired, OSError):
            return False

    def inspect_device(self, serial: Optional[str] = None) -> DeviceInfo:
        """Inspect the active (or specified) Android device, root status, and HiTV storage mounts."""
        devs = self.list_devices()
        if not devs:
            raise AdbError("No Android device detected over ADB. Connect via USB with USB Debugging enabled.")

        chosen: Optional[Tuple[str, str, str]] = None
        if serial:
            for d in devs:
                if d[0] == serial:
                    chosen = d
                    break
        if chosen is None:
            # Prefer an authorized 'device' entry first
            online = [d for d in devs if d[1] == "device"]
            chosen = online[0] if online else devs[0]

        dev_serial, state, model_hint = chosen
        if state == "unauthorized":
            raise AdbError(
                f"Device {dev_serial} is unauthorized. Unlock your phone/tablet screen and tap 'Allow USB debugging'."
            )
        if state != "device":
            raise AdbError(f"Device {dev_serial} is in state '{state}' (expected 'device').")

        props_raw = self.shell_text(
            dev_serial,
            "getprop ro.product.model; getprop ro.build.version.release; getprop ro.build.version.sdk",
            as_root=False,
            timeout=10,
        )
        lines = [ln.strip() for ln in props_raw.splitlines() if ln.strip()]
        model = lines[0] if len(lines) >= 1 else model_hint
        android_ver = lines[1] if len(lines) >= 2 else "?"
        try:
            sdk_int = int(lines[2]) if len(lines) >= 3 else 0
        except ValueError:
            sdk_int = 0

        is_rooted = self.check_root(dev_serial)
        detected_pkg, roots = self.discover_hitv_storage(dev_serial, is_rooted=is_rooted)
        return DeviceInfo(
            serial=dev_serial,
            model=model,
            android_version=android_ver,
            sdk_int=sdk_int,
            is_rooted=is_rooted,
            hitv_roots=roots,
            state=state,
            hitv_pkg=detected_pkg,
        )

    def discover_hitv_roots(self, serial: str, is_rooted: bool) -> List[str]:
        """Backward-compatible wrapper returning discovered Download roots for any `com.hitv*` package."""
        _pkg, roots = self.discover_hitv_storage(serial, is_rooted=is_rooted)
        return roots

    def discover_hitv_storage(self, serial: str, is_rooted: bool) -> Tuple[str, List[str]]:
        """
        Dynamically scan internal storage (`/sdcard`) and all external microSD mounts
        (`/storage/*` and `/mnt/media_rw/*`) for ANY HiTV package matching `com.hitv*`
        (e.g. `com.hitv.savita`, `com.hitv.drama`, `com.hitv.app`) in 100% read-only mode.
        Returns `(detected_package_name, active_download_roots)`.
        """
        probe_script = f"""
for base in /sdcard /storage/* {"/mnt/media_rw/*" if is_rooted else ""}; do
  [ -d "$base/Android/data" ] || continue
  case "$base" in
    /storage/emulated|/storage/self|/storage/persist) continue ;;
  esac
  for pkgdir in "$base"/Android/data/com.hitv*; do
    [ -d "$pkgdir" ] || continue
    pkg=$(basename "$pkgdir")
    dl="$pkgdir/files/Download"
    if [ -d "$dl" ]; then
      cnt=$(find "$dl" -maxdepth 3 -type f 2>/dev/null | head -n 5 | wc -l)
      echo "CANDIDATE|$pkg|$dl|$cnt"
    else
      echo "PKGONLY|$pkg"
    fi
  done
done
pm list packages com.hitv 2>/dev/null | sed 's/^package://'
"""
        out = self.shell_text(serial, probe_script, as_root=is_rooted, timeout=15)
        raw_candidates: List[Tuple[str, str, int]] = []  # (pkg, dl_path, cnt)
        seen_pkgs: List[str] = []

        for ln in out.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            if ln.startswith("CANDIDATE|"):
                parts = ln.split("|", 3)
                if len(parts) == 4:
                    _, pkg, path, cnt_s = parts
                    try:
                        cnt = int(cnt_s.strip())
                    except ValueError:
                        cnt = 0
                    raw_candidates.append((pkg.strip(), path.rstrip("/"), cnt))
                    if pkg.strip() not in seen_pkgs:
                        seen_pkgs.append(pkg.strip())
            elif ln.startswith("PKGONLY|"):
                pkg = ln.split("|", 1)[1].strip()
                if pkg and pkg not in seen_pkgs:
                    seen_pkgs.append(pkg)
            elif ln.startswith("com.hitv"):
                if ln not in seen_pkgs:
                    seen_pkgs.append(ln)

        # Sort so /mnt/media_rw comes before /storage for same volume UUID, and non-empty comes first
        raw_candidates.sort(key=lambda item: (0 if item[1].startswith("/mnt/media_rw/") else 1, -item[2]))

        seen_vol_pkg = set()
        active_roots: List[str] = []
        primary_pkg: Optional[str] = None

        for pkg, path, cnt in raw_candidates:
            if path.startswith("/mnt/media_rw/"):
                vol_id = path.split("/")[3]
            elif path.startswith("/storage/"):
                vol_id = path.split("/")[2]
            else:
                vol_id = "internal_emulated"

            dedup_key = (vol_id, pkg)
            if dedup_key in seen_vol_pkg:
                continue
            if cnt > 0:
                seen_vol_pkg.add(dedup_key)
                active_roots.append(path)
                if primary_pkg is None:
                    primary_pkg = pkg

        if not active_roots and raw_candidates:
            active_roots.append(raw_candidates[0][1])
            if primary_pkg is None:
                primary_pkg = raw_candidates[0][0]

        if primary_pkg is None:
            primary_pkg = seen_pkgs[0] if seen_pkgs else HITV_PKG

        return primary_pkg, active_roots

    def stream_chunks_to_file(
        self,
        serial: str,
        downloads_root: str,
        chunks: List[ChunkRef],
        dst_file: str,
        as_root: bool = False,
        batch_size: int = 180,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> int:
        """
        Stream ordered `.v3.exo` chunks into `dst_file` using Windows-safe argv batches (`150-200` chunks/call).
        100% read-only on the Android device.
        """
        total_expected = sum(c.length for c in chunks)
        written = 0
        os.makedirs(os.path.dirname(os.path.abspath(dst_file)), exist_ok=True)

        with open(dst_file, "wb") as out_f:
            for start in range(0, len(chunks), batch_size):
                if cancel_check and cancel_check():
                    raise CancelledError("Export cancelled by user.")
                batch = chunks[start : start + batch_size]
                joined_rels = " ".join(f"'{c.rel_path}'" if " " in c.rel_path else c.rel_path for c in batch)
                cmd = f"cd '{downloads_root}' && cat {joined_rels}"
                data = self.exec_out_bytes(serial, cmd, as_root=as_root, timeout=120)
                out_f.write(data)
                written += len(data)
                if progress_cb:
                    progress_cb(written, total_expected)

        return written

    def open_hitv_app(self, serial: str, pkg: Optional[str] = None) -> None:
        """
        Launch the detected `com.hitv*` package ONLY when explicitly consented by the user.
        Dynamically resolves its launcher activity via `cmd package resolve-activity --brief <pkg>`,
        with `am start` and `monkey` fallbacks.
        """
        target_pkg = (pkg or "").strip() or HITV_PKG
        resolved_out = self.shell_text(
            serial,
            f"cmd package resolve-activity --brief '{target_pkg}' 2>/dev/null || true",
            as_root=False,
            timeout=10,
        )
        comp = parse_resolved_activity(resolved_out, pkg_prefix=target_pkg) or f"{target_pkg}/.MainActivity"
        script = (
            f"am start -n '{comp}' >/dev/null 2>&1 || "
            f"monkey -p '{target_pkg}' -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1"
        )
        self.shell_text(serial, script, as_root=False, timeout=15)

    def dump_ui_hierarchy_xml(self, serial: str, as_root: bool = False) -> str:
        """
        Read-only capture of currently visible Android UI accessibility XML via
        `uiautomator dump --compressed /data/local/tmp/hitv_ui.xml` (retrying once if busy).
        """
        tmp_remote = "/data/local/tmp/hitv_ui.xml"
        script = (
            f"rm -f '{tmp_remote}' 2>/dev/null; "
            f"uiautomator dump --compressed '{tmp_remote}' >/dev/null 2>&1 || "
            f"(sleep 0.8 && uiautomator dump --compressed '{tmp_remote}' >/dev/null 2>&1) || "
            f"uiautomator dump '{tmp_remote}' >/dev/null 2>&1; "
            f"cat '{tmp_remote}' 2>/dev/null; "
            f"rm -f '{tmp_remote}' 2>/dev/null"
        )
        xml_out = self.shell_text(serial, script, as_root=as_root, timeout=30)
        start_idx = xml_out.find("<?xml")
        if start_idx == -1:
            start_idx = xml_out.find("<hierarchy")
        if start_idx == -1:
            raise AdbError(
                "Could not capture UI XML from device screen. Make sure the screen is unlocked and HiTV is visible."
            )
        return xml_out[start_idx:].strip()
