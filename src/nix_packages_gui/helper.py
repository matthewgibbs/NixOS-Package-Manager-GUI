"""Privileged helper, run as root through pkexec.

Commands:

``apply [--config-dir DIR] [--flake-host HOST] [--unfree NAME]... [--allow-all-unfree]
[--option ATTR:PATH=true|false]... [--group ATTR:USER:GROUP]... -- ATTR...``
    Rewrite ``DIR/nix-packages-gui.nix`` (``/etc/nixos`` by default) so it
    lists the given packages, allowed unfree packages and additional NixOS
    options chosen for a package, then rebuild. A
    configuration folder with a ``flake.nix`` is rebuilt with
    ``nixos-rebuild switch --flake DIR#HOST``. If the rebuild fails the
    previous file is put back, so a bad package never leaves the
    configuration broken.

``upgrade [--config-dir DIR] [--flake-host HOST]``
    Update channels or the system flake's inputs and rebuild.

``rollback N``
    Switch the system back (or forward) to generation N.

``gc --older-than DAYS``
    Delete system generations older than DAYS days and unused store paths.

Every argument is checked against a strict pattern before it is used, so the
caller cannot inject Nix code or extra command-line options.

The app can't signal a root process, so to cancel it writes "cancel" to our
standard input. That stops a download or build, but not a system that is
already being switched to: stopping halfway would leave it half configured.
"""

from __future__ import annotations

import argparse
import os
import pwd
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from .backends import (
    FLAKE_HOST_RE,
    MANAGED_FILE,
    UNFREE_NAME_RE,
    check_membership,
    check_option,
    git_track,
    is_valid_attr,
    parse_config,
    render_module,
)

SYSTEM_PATH = "/run/wrappers/bin:/run/current-system/sw/bin:/nix/var/nix/profiles/default/bin"
SYSTEM_PROFILE = Path("/nix/var/nix/profiles/system")


def _rebuild(*args: str) -> list[str]:
    """nixos-rebuild, asking for machine-readable progress when it supports that.

    The Python rewrite (the default from NixOS 25.11) passes --log-format on to
    Nix, which lets the app show a percentage. The older shell script didn't.
    """
    argv = ["nixos-rebuild", *args]
    path = shutil.which("nixos-rebuild", path=SYSTEM_PATH + ":" + os.environ.get("PATH", ""))
    try:
        legacy = path is not None and b"extraBuildFlags" in Path(path).resolve().read_bytes()
    except OSError:
        legacy = True
    if path and not legacy:
        argv += ["--log-format", "internal-json"]
    return argv


CANCELLED = 130
_cancel = threading.Event()
_child_lock = threading.Lock()
_child: subprocess.Popen | None = None


def _command_lines(group: int) -> list[str]:
    """Command lines of every process in a process group."""
    result = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if os.getpgid(int(entry.name)) == group:
                result.append((entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace"))
        except OSError:
            continue  # it has finished
    return result


def _is_switching(command_lines: list[str]) -> bool:
    """Whether the new system is being activated. nixos-rebuild does that directly or through systemd-run."""
    return any("switch-to-configuration" in line for line in command_lines)


def request_cancel() -> bool:
    """Stop the running command, unless the system is already switching. Returns whether it will stop."""
    with _child_lock:
        child = _child
        if child is not None and child.poll() is None:
            if _is_switching(_command_lines(child.pid)):
                print("It’s too late to cancel: the system is already switching.", flush=True)
                return False
            print("Cancelling…", flush=True)
            _cancel.set()
            os.killpg(child.pid, signal.SIGINT)
            return True
    _cancel.set()
    return True


def _watch_stdin() -> None:
    # Only the word "cancel" counts. End of file just means that the app closed, and
    # a rebuild that has started should then finish.
    try:
        for line in sys.stdin:
            if line.strip() == "cancel":
                request_cancel()
    except (OSError, ValueError):
        pass  # nobody is there to cancel


def _run(argv: list[str]) -> int:
    global _child
    with _child_lock:
        if _cancel.is_set():
            return CANCELLED
        print("$ " + " ".join(argv), flush=True)
        _child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, process_group=0)
    code = _child.wait()
    with _child_lock:
        _child = None
    return code


def _write_atomic(path: Path, text: str, owner: tuple[int, int] | None = None) -> None:
    # mkstemp creates a new file with O_EXCL, so a planted symlink can't redirect the write.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        if owner is not None:
            os.chown(tmp, *owner)  # keep a user's own config checkout editable by them
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _read_existing(path: Path) -> str | None:
    """Read the managed file without following symlinks. Returns None if it doesn't exist."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise OSError(f"{path} is not a regular file")
        return f.read()


def _uses_flake(config_dir: Path) -> bool:
    return (config_dir / "flake.nix").exists()


def check_config_dir(path: str, caller_uid: int | None = None) -> Path:
    """The real path of a configuration folder we may write to.

    It must be an absolute path to a directory owned by root or by the user who
    ran pkexec, and not writable by anyone else, so the helper can't be pointed
    at another user's files.
    """
    if not path.startswith("/"):
        raise ValueError(f"The configuration folder must be an absolute path: {path!r}")
    real = Path(os.path.realpath(path))
    st = os.stat(real)
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"{real} is not a folder")
    allowed = {0} | ({caller_uid} if caller_uid is not None else set())
    if st.st_uid not in allowed:
        raise ValueError(f"{real} belongs to another user")
    if st.st_mode & stat.S_IWOTH or (st.st_mode & stat.S_IWGRP and st.st_gid != 0):
        raise ValueError(f"{real} can be changed by other users")
    return real


def _caller_uid() -> int | None:
    try:
        return int(os.environ["PKEXEC_UID"])
    except (KeyError, ValueError):
        return None


def rebuild_command(config_dir: Path, flake_host: str = "", action: str = "switch", upgrade: bool = False) -> list[str]:
    if flake_host and not FLAKE_HOST_RE.match(flake_host):
        raise ValueError(f"Not a valid host name: {flake_host!r}")
    if _uses_flake(config_dir):
        target = f"{config_dir}#{flake_host}" if flake_host else str(config_dir)
        return _rebuild(action, "--flake", target)
    extra = ["--upgrade"] if upgrade else []
    if config_dir != MANAGED_FILE.parent:
        extra += ["-I", f"nixos-config={config_dir / 'configuration.nix'}"]
    return _rebuild(action, *extra)


def apply(
    attrs: list[str],
    managed_file: Path = MANAGED_FILE,
    rebuild: list[str] | None = None,
    unfree: list[str] | None = None,
    allow_all_unfree: bool = False,
    flake_host: str = "",
    options: dict[str, dict[str, bool]] | None = None,
    groups: dict[str, list[str]] | None = None,
) -> int:
    unfree = unfree or []
    bad = [a for a in attrs if not is_valid_attr(a)] + [n for n in unfree if not UNFREE_NAME_RE.match(n)]
    if bad:
        print(f"Refusing invalid package names: {', '.join(bad)}", file=sys.stderr)
        return 2
    try:
        previous = _read_existing(managed_file)
    except OSError as err:
        # A symlink or other special file here was not written by us; refuse to touch it.
        print(f"Refusing to change {managed_file}: {err}", file=sys.stderr)
        return 2
    config_dir = managed_file.parent
    try:
        st = os.stat(config_dir)
        owner = (st.st_uid, st.st_gid) if st.st_uid != os.geteuid() else None
    except FileNotFoundError:
        owner = None
    new_text = render_module(attrs, unfree, allow_all_unfree, options=options, groups=groups)
    config_dir.mkdir(parents=True, exist_ok=True)
    _write_atomic(managed_file, new_text, owner)
    print(f"Wrote {managed_file} with {len({*attrs, *(options or {}), *(groups or {})})} package(s).", flush=True)

    # Flakes only see files that git knows about. In a user's own checkout, run git
    # as that user: git refuses to work in other users' repositories as root.
    run_as: list[str] = []
    if owner is not None:
        try:
            run_as = ["runuser", "-u", pwd.getpwuid(owner[0]).pw_name, "--"]
        except KeyError:
            run_as = []
    track = git_track(config_dir, managed_file.name, run_as)
    if track:
        _run(track)

    code = _run(rebuild or rebuild_command(config_dir, flake_host))
    if code != 0:
        what = "was cancelled" if _cancel.is_set() else "failed"
        print(f"The rebuild {what}, so the previous package list has been restored.", flush=True)
        if previous is None:
            managed_file.unlink(missing_ok=True)
        else:
            _write_atomic(managed_file, previous, owner)
    return code


def upgrade(config_dir: Path = MANAGED_FILE.parent, flake_host: str = "") -> int:
    if _uses_flake(config_dir):
        lock = config_dir / "flake.lock"
        try:
            previous = _read_existing(lock)
        except OSError:
            previous = None  # a symlink or something else we shouldn't rewrite
        code = _run(["nix", "--extra-experimental-features", "nix-command flakes", "flake", "update", "--flake", str(config_dir)])
        if code == 0:
            code = _run(rebuild_command(config_dir, flake_host))
        if code != 0 and previous is not None and _read_existing(lock) != previous:
            st = os.stat(lock)
            _write_atomic(lock, previous, (st.st_uid, st.st_gid))
            print("The update didn’t finish, so flake.lock has been put back as it was.", flush=True)
        return code
    return _run(rebuild_command(config_dir, flake_host, upgrade=True))


def rollback(generation: int, profile: Path = SYSTEM_PROFILE) -> int:
    link = profile.parent / f"{profile.name}-{generation}-link"
    if not link.is_symlink():
        print(f"There is no system generation {generation}.", file=sys.stderr)
        return 2
    code = _run(["nix-env", "--profile", str(profile), "--switch-generation", str(generation)])
    if code != 0:
        return code
    return _run([str(profile / "bin" / "switch-to-configuration"), "switch"])


def collect_garbage(days: int, profile: Path = SYSTEM_PROFILE) -> int:
    code = _run(["nix-collect-garbage", "--delete-older-than", f"{days}d"])
    if code != 0:
        return code
    # Take the deleted generations out of the boot menu too.
    return _run([str(profile / "bin" / "switch-to-configuration"), "boot"])


def parse_extra(options: list[str], groups: list[str]) -> tuple[dict[str, dict[str, bool]], dict[str, list[str]]]:
    """Decode and check ``--option ATTR:PATH=true`` and ``--group ATTR:USER:GROUP``."""
    parsed: dict[str, dict[str, bool]] = {}
    memberships: dict[str, list[str]] = {}
    for text in options:
        attr, _, setting = text.partition(":")
        path, _, value = setting.partition("=")
        if not is_valid_attr(attr) or value not in ("true", "false"):
            raise ValueError(f"Not a valid option: {text!r}")
        parsed.setdefault(attr, {})[check_option(path)] = value == "true"
    for text in groups:
        attr, _, member = text.partition(":")
        if not is_valid_attr(attr):
            raise ValueError(f"Not a valid group membership: {text!r}")
        check_membership(member)
        memberships.setdefault(attr, []).append(member)
    return parsed, memberships


def check_members(groups: dict[str, list[str]], managed_file: Path, caller_uid: int | None) -> None:
    """People can only add themselves to a group. Memberships already in the file may stay."""
    try:
        existing = parse_config(_read_existing(managed_file) or "")
    except OSError:
        existing = parse_config("")
    kept = {m for members in existing.groups.values() for m in members}
    try:
        caller = pwd.getpwuid(caller_uid).pw_name if caller_uid is not None else ""
    except KeyError:
        caller = ""
    for member in {m for members in groups.values() for m in members} - kept:
        if check_membership(member)[0] != caller:
            raise ValueError(f"You can only add yourself to a group, not {member!r}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nix-packages-gui-helper")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("apply", "upgrade"):
        p = sub.add_parser(name)
        p.add_argument("--config-dir", default=str(MANAGED_FILE.parent))
        p.add_argument("--flake-host", default="")
        if name == "apply":
            p.add_argument("--unfree", action="append", default=[])
            p.add_argument("--allow-all-unfree", action="store_true")
            p.add_argument("--option", action="append", default=[])
            p.add_argument("--group", action="append", default=[])
            p.add_argument("attrs", nargs="*")
    p = sub.add_parser("rollback")
    p.add_argument("generation", type=int)
    p = sub.add_parser("gc")
    p.add_argument("--older-than", type=int, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    os.environ["PATH"] = SYSTEM_PATH + ":" + os.environ.get("PATH", "")
    if os.geteuid() != 0:
        print("This helper must be run as root (through pkexec).", file=sys.stderr)
        return 1
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exit_:
        return int(exit_.code or 2)
    threading.Thread(target=_watch_stdin, daemon=True).start()
    try:
        if args.command in ("apply", "upgrade"):
            if args.flake_host and not FLAKE_HOST_RE.match(args.flake_host):
                raise ValueError(f"Not a valid host name: {args.flake_host!r}")
            config_dir = check_config_dir(args.config_dir, _caller_uid())
            if args.command == "upgrade":
                return upgrade(config_dir, args.flake_host)
            options, groups = parse_extra(args.option, args.group)
            managed_file = config_dir / MANAGED_FILE.name
            check_members(groups, managed_file, _caller_uid())
            return apply(
                args.attrs, managed_file=managed_file, unfree=args.unfree,
                allow_all_unfree=args.allow_all_unfree, flake_host=args.flake_host, options=options, groups=groups,
            )
        if args.command == "rollback":
            if args.generation < 1:
                raise ValueError("Generation numbers start at 1")
            return rollback(args.generation)
        if args.command == "gc":
            if not 1 <= args.older_than <= 3650:
                raise ValueError("--older-than must be between 1 and 3650 days")
            return collect_garbage(args.older_than)
    except (ValueError, OSError) as err:
        print(str(err), file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
