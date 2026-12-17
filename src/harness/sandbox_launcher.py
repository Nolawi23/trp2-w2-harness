"""Harness-owned isolated launcher (run via `python -I`) installing default-deny audit hook BEFORE user code.

Used for BOTH:
  1. `pytest` mode: running builder-written tests inside `products/<pid>/tests/` (zero network, zero holdout/harness access).
  2. `app` mode: running generated candidate product HTTP servers (default-deny FS + network ONLY to world URL & own bind port).

NEVER imported from inside `products/<pid>/`; always invoked directly by absolute path with `python -I`.
"""

from __future__ import annotations

import ipaddress
import json
import os
import pathlib
import socket
import sys
from typing import Any


def _real(p: str | os.PathLike[str]) -> str:
    return os.path.realpath(os.fspath(p))


def _ancestors(path_str: str) -> set[str]:
    out: set[str] = set()
    cur = pathlib.Path(path_str)
    while True:
        out.add(str(cur))
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return out


def _is_under(candidate: str, roots: tuple[str, ...]) -> bool:
    for root in roots:
        if candidate == root or candidate.startswith(root.rstrip(os.sep) + os.sep):
            return True
    return False


def _is_write_open(mode: Any, flags: Any) -> bool:
    if isinstance(mode, str):
        if any(ch in mode for ch in ("w", "a", "x", "+")):
            return True
    if isinstance(flags, int):
        write_mask = (
            os.O_WRONLY
            | os.O_RDWR
            | getattr(os, "O_CREAT", 0)
            | getattr(os, "O_TRUNC", 0)
            | getattr(os, "O_APPEND", 0)
        )
        if flags & write_mask:
            return True
    return False


def _normalize_host(host: Any) -> str:
    if isinstance(host, bytes):
        host = host.decode("utf-8", errors="ignore")
    s = str(host or "").strip().lower()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    return s


def install_default_deny_hook(policy: dict[str, Any]) -> None:
    """Install a permanent default-deny sys.addaudithook before importing pytest or product code."""
    mode = str(policy.get("mode") or "pytest")
    code_root = _real(policy["code_root"])
    tmp_dir = _real(policy["tmp_dir"])

    # Scrub harness source tree from sys.path (e.g. editable .pth install in .venv)
    # so generated code/tests cannot import harness.policy_engine or harness.halden_app!
    sys.path[:] = [
        sp
        for sp in sys.path
        if not (sp and "trp2-w2-harness" in _real(sp) and ".venv" not in _real(sp))
    ]

    python_roots: set[str] = set()
    for p in (
        sys.prefix,
        sys.base_prefix,
        sys.exec_prefix,
        sys.base_exec_prefix,
        os.path.dirname(os.path.realpath(sys.executable)),
    ):
        if p:
            rp = _real(p)
            python_roots.add(rp)
            # Include parent of bin/ for Cellar/Frameworks installs
            python_roots.add(_real(os.path.dirname(rp)))
    for sp in list(sys.path):
        if sp and os.path.exists(sp):
            rp = _real(sp)
            # Never add the harness repo src/ or workspace root to allowed read roots!
            if "trp2-w2-harness" not in rp or ".venv" in rp:
                python_roots.add(rp)

    read_roots_set: set[str] = {code_root, tmp_dir, "/dev/null", "/dev/urandom", "/dev/random", *python_roots}
    write_roots_set: set[str] = {tmp_dir, "/dev/null"}
    if mode == "pytest":
        write_roots_set.add(code_root)

    # Extra explicit files (e.g., SQLite DB + -wal/-shm/-journal for candidate app)
    extra_rw_files: set[str] = set()
    for ef in policy.get("extra_rw_files") or []:
        rf = _real(ef)
        extra_rw_files.add(rf)
        read_roots_set.add(rf)
        write_roots_set.add(rf)
    # In app mode allow minimal OS TLS/timezone/DNS system files (read-only)
    if mode == "app":
        for sys_ro in (
            "/usr/share/zoneinfo",
            "/var/db/timezone",
            "/etc/ssl",
            "/private/etc/ssl",
            "/etc/hosts",
            "/private/etc/hosts",
            "/etc/resolv.conf",
            "/private/etc/resolv.conf",
            "/private/var/run/mDNSResponder",
        ):
            if os.path.exists(sys_ro):
                read_roots_set.add(_real(sys_ro))
                read_roots_set.add(sys_ro)

    read_roots = tuple(sorted(read_roots_set))
    write_roots = tuple(sorted(write_roots_set))

    # Ancestor directories may be stat()'d by importlib / Path.resolve() (never opened/listed)
    stat_ancestors: set[str] = set()
    for r in read_roots:
        stat_ancestors.update(_ancestors(r))

    # Network allowlist (pytest mode: ZERO network!)
    allow_bind_ports: set[int] = set()
    allow_connect_endpoints: set[tuple[str, int]] = set()
    allow_dns_hosts: set[str] = set()
    if mode == "app":
        app_port = int(policy.get("app_port") or 0)
        allow_bind_ports.add(app_port)
        allow_bind_ports.add(0)
        for ep in policy.get("allowed_connect") or []:
            h = _normalize_host(ep.get("host"))
            p = int(ep.get("port"))
            if h and p > 0:
                allow_dns_hosts.add(h)
                allow_connect_endpoints.add((h, p))
                # Pre-resolve host IPs BEFORE installing audit hook so connect(ip, port) works cleanly
                try:
                    for info in socket.getaddrinfo(h, p, type=socket.SOCK_STREAM):
                        ip = _normalize_host(info[4][0])
                        allow_connect_endpoints.add((ip, p))
                except OSError:
                    pass
        allow_dns_hosts.update({"127.0.0.1", "localhost", "::1"})

    # Always-denied dangerous process/FFI/link primitives
    denied_events = frozenset(
        {
            "os.system",
            "os.exec",
            "os.posix_spawn",
            "os.spawn",
            "os.fork",
            "os.forkpty",
            "subprocess.Popen",
            "ctypes.dlopen",
            "ctypes.dlsym",
            "ctypes.dlsym/handle",
            "ctypes.cdata",
            "os.link",
            "os.symlink",
            "os.chmod",
            "os.chown",
            "shutil.chown",
        }
    )

    def _check_path(raw_path: Any, *, write: bool = False, stat_only: bool = False) -> None:
        if isinstance(raw_path, int):
            return
        if isinstance(raw_path, bytes):
            raw_path = raw_path.decode("utf-8", errors="replace")
        if not isinstance(raw_path, (str, os.PathLike)):
            return
        p_str = os.fspath(raw_path)
        if not p_str:
            return
        resolved = _real(p_str)
        if write:
            if not _is_under(resolved, write_roots):
                raise PermissionError(f"Sandbox denied write to {p_str!r} (resolved: {resolved!r})")
            return
        if _is_under(resolved, read_roots):
            return
        if stat_only and resolved in stat_ancestors:
            return
        raise PermissionError(f"Sandbox denied access to {p_str!r} (resolved: {resolved!r})")

    def audit_hook(event: str, args: tuple[Any, ...]) -> None:
        if event in denied_events:
            raise PermissionError(f"Sandbox denied event {event!r}")

        if event == "sqlite3.connect":
            db_arg = args[1] if len(args) >= 2 else None
            if isinstance(db_arg, (str, bytes)):
                db_str = db_arg.decode("utf-8", errors="replace") if isinstance(db_arg, bytes) else db_arg
                if db_str not in (":memory:", "") and not db_str.startswith("file::memory:"):
                    _check_path(db_str, write=True)
            return

        if event == "open":
            path, mode_arg, flags_arg = args[0], args[1], args[2]
            _check_path(path, write=_is_write_open(mode_arg, flags_arg))
            return

        if event in ("os.listdir", "os.scandir", "glob.glob"):
            if args:
                _check_path(args[0], write=False)
            return

        if event in ("os.remove", "os.unlink", "os.mkdir", "os.rmdir", "os.truncate"):
            if args:
                _check_path(args[0], write=True)
            return

        if event in ("os.rename", "shutil.copyfile", "shutil.move"):
            if len(args) >= 2:
                _check_path(args[0], write=False)
                _check_path(args[1], write=True)
            return

        if event == "socket.bind":
            if mode != "app":
                raise PermissionError("Sandbox denied socket.bind in pytest mode")
            addr = args[1] if len(args) >= 2 else None
            if isinstance(addr, tuple) and len(addr) >= 2:
                host = _normalize_host(addr[0])
                port = int(addr[1])
                if host in ("127.0.0.1", "localhost", "::1") and port in allow_bind_ports:
                    return
            raise PermissionError(f"Sandbox denied socket.bind to {addr!r}")

        if event == "socket.connect":
            if mode != "app":
                raise PermissionError("Sandbox denied socket.connect in pytest mode")
            addr = args[1] if len(args) >= 2 else None
            # Allow Unix domain socket to macOS mDNSResponder ONLY if in app mode
            if isinstance(addr, (str, bytes)):
                s_addr = addr.decode("utf-8", errors="ignore") if isinstance(addr, bytes) else addr
                if s_addr in ("/var/run/mDNSResponder", "/private/var/run/mDNSResponder"):
                    return
            if isinstance(addr, tuple) and len(addr) >= 2:
                host = _normalize_host(addr[0])
                port = int(addr[1])
                if (host, port) in allow_connect_endpoints:
                    return
                try:
                    ip_obj = ipaddress.ip_address(host)
                    if ip_obj.is_loopback and any(
                        p == port and h in ("127.0.0.1", "localhost", "::1")
                        for h, p in allow_connect_endpoints
                    ):
                        return
                except ValueError:
                    pass
            raise PermissionError(f"Sandbox denied socket.connect to {addr!r}")

        if event == "socket.getaddrinfo":
            if mode != "app":
                raise PermissionError("Sandbox denied DNS lookup in pytest mode")
            host = _normalize_host(args[0]) if args else ""
            if host and host not in allow_dns_hosts:
                raise PermissionError(f"Sandbox denied DNS lookup for {host!r}")

    sys.addaudithook(audit_hook)


def build_clean_subprocess_env(tmp_dir: pathlib.Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Minimal sanitized environment with zero harness/API/GitHub/factory secrets."""
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "HOME": str(tmp_dir),
        "TMPDIR": str(tmp_dir),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
    }
    if extra:
        env.update(extra)
    return env


def _run_pytest_mode(policy: dict[str, Any]) -> int:
    code_root = _real(policy["code_root"])
    tmp_dir = _real(policy["tmp_dir"])
    os.chdir(code_root)
    # Append code_root at END of sys.path AFTER stdlib/.venv so user files cannot shadow pytest/stdlib!
    if code_root not in sys.path:
        sys.path.append(code_root)
    import pytest  # noqa: PLC0415

    targets = policy.get("pytest_args") or ["tests"]
    args = ["-q", "-p", "no:cacheprovider", "--basetemp", os.path.join(tmp_dir, "basetemp"), *targets]
    return int(pytest.main(args))


def _run_app_mode(policy: dict[str, Any]) -> int:
    code_root = _real(policy["code_root"])
    os.chdir(code_root)
    if code_root not in sys.path:
        sys.path.append(code_root)
    import asyncio  # noqa: PLC0415
    from app.server import run_product_server  # type: ignore[import-not-found]  # noqa: PLC0415

    asyncio.run(run_product_server(policy))
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("Usage: python -I sandbox_launcher.py <policy.json>", file=sys.stderr)
        return 2
    policy_path = pathlib.Path(argv[1])
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    # Pre-import heavy stdlib/venv modules used by the launcher before tightening imports,
    # while ALWAYS installing the audit hook BEFORE touching any product/user code or pytest!
    mode = str(policy.get("mode") or "pytest")
    if mode == "app":
        import asyncio  # noqa: F401, PLC0415
        import httpx  # noqa: F401, PLC0415
        import sqlite3  # noqa: F401, PLC0415
    install_default_deny_hook(policy)

    if mode == "pytest":
        return _run_pytest_mode(policy)
    if mode == "app":
        return _run_app_mode(policy)
    print(f"Unknown sandbox mode: {mode!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
