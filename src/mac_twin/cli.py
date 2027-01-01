"""Capture a Mac's setup into a folder and apply it on another Mac."""

from __future__ import annotations

import argparse
import difflib
import fnmatch
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable
from pathlib import Path

CONFIG_NAME = "mac-twin.toml"
DEFAULT_CONFIG = """\
# What mac-twin captures. Dotfile paths are relative to your home folder.
domains = ["com.apple.dock", "com.apple.finder"]
# A folder such as ".config/nvim" takes every file in it, except names or paths that match `exclude`.
dotfiles = [".zshrc", ".gitconfig"]
exclude = ["*.log", "cache"]

# Settings that change all the time can be left out, per domain (* matches anything):
# [ignore]
# "com.apple.finder" = ["FXRecentFolders", "NSWindow Frame *"]
"""
DOMAIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# Files that usually hold credentials. mac-twin refuses to copy them into a folder meant for git.
SECRET_PATHS = (
    ".ssh", ".gnupg", ".aws", ".kube", ".netrc", ".npmrc", ".pypirc",
    ".docker/config.json", ".config/gh/hosts.yml",
)
# Lines that look like a credential. Known token formats, plus NAME=value where the name says it is one.
# The value needs a digit and must not be a reference ($VAR, `command`, a path, op://...), so that settings
# such as `password_command = security` or `GITHUB_TOKEN=$(gh auth token)` pass.
# Look-aheads are bounded, so a long line of repeated text cannot make the scan crawl.
SECRET_PATTERNS = (
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),
    ("a GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{40})")),
    ("a GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20}")),
    ("an npm token", re.compile(r"\bnpm_[A-Za-z0-9]{36}")),
    ("a Slack token", re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10}")),
    ("an AWS access key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("a Google API key", re.compile(r"\bAIza[A-Za-z0-9_-]{35}")),
    ("an API key", re.compile(r"\b[sr]k[-_](?=[A-Za-z_-]{0,40}\d)[A-Za-z0-9_-]{20}")),
    ("a URL with a password", re.compile(r"://[^\s/:@]*:(?![$<{])[^\s/@]+@")),
    ("a password or token", re.compile(
        r"(?:token|secret|passw(?:or)?d|(?:api|access|secret)[_-]?key)[\"']?\s*[=:]\s*[\"']?"
        r"(?![$`(/~<{]|op://)(?=[^\s\"']{0,100}\d)[^\s\"']{8}", re.IGNORECASE)),
)
# Never taken from a dotfile folder: a nested .git would break the git repository the setup folder lives in.
ALWAYS_EXCLUDED = (".git", ".DS_Store")
SECTIONS = ("brew", "defaults", "dotfiles", "mas")
BACKUP_DIR = ".mac-twin-backup"
# Inside a backup folder: what restore needs besides the overwritten dotfiles.
#   created/<path>                    a dotfile that did not exist before, as mac-twin wrote it
#   defaults/<domain>.before.plist    the settings domain before the change
#   defaults/<domain>.after.plist     the same domain with the change
RECORDS = ".mac-twin"
BACKUP_NAME_RE = re.compile(r"^\d{8}-\d{6}$")


class ConfigError(Exception):
    pass


def run(cmd: list[str], text: bool = True, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    """Run without a shell; exit codes outside `ok` raise CalledProcessError."""
    res = subprocess.run(cmd, check=False, capture_output=True, text=text)
    if res.returncode not in ok:
        raise subprocess.CalledProcessError(res.returncode, cmd, res.stdout, res.stderr)
    return res


def holds_secrets(path: str) -> bool:
    """True if a SECRET_PATHS name is anywhere in the path. The disk of a Mac usually ignores case, so .SSH is .ssh."""
    return any(f"/{s}/" in f"/{path.casefold()}/" for s in SECRET_PATHS)


def check_dotfile(rel: object) -> str:
    if not isinstance(rel, str) or not rel.strip():
        raise ConfigError(f"dotfile entry must be a non-empty string: {rel!r}")
    p = Path(rel.removeprefix("~/"))
    if not p.parts or p.parts[0].startswith("~"):
        raise ConfigError(f"dotfile must be a path inside your home folder, like .zshrc or ~/.zshrc: {rel}")
    if p.is_absolute() or ".." in p.parts:
        raise ConfigError(f"dotfile must be a path inside your home folder: {rel}")
    norm = p.as_posix()
    if holds_secrets(norm):
        raise ConfigError(f"refusing {rel}: it usually contains secrets")
    if p.parts[0].casefold() == RECORDS:
        raise ConfigError(f"refusing {rel}: mac-twin uses that name inside its backups")
    return norm


def load_config(folder: Path) -> tuple[list[str], list[str], list[str], dict[str, list[str]]]:
    path = folder / CONFIG_NAME
    if not path.is_file():
        raise ConfigError(f"{path} not found; run 'mac-twin init {folder}' first")
    try:
        data = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e
    domains = data.get("domains", [])
    dotfiles = data.get("dotfiles", [])
    if not isinstance(domains, list) or not isinstance(dotfiles, list):
        raise ConfigError(f"{path}: domains and dotfiles must be lists")
    for d in domains:
        if not isinstance(d, str) or not DOMAIN_RE.match(d):
            raise ConfigError(f"invalid defaults domain: {d!r}")
    exclude = data.get("exclude", [])
    if not isinstance(exclude, list) or not all(isinstance(p, str) and p.strip("/") for p in exclude):
        raise ConfigError(f"{path}: exclude must be a list of names or glob patterns")
    ignore = data.get("ignore", {})
    if not isinstance(ignore, dict):
        raise ConfigError(f"{path}: ignore must be a table, [ignore]")
    for d, keys in ignore.items():
        if not isinstance(keys, list) or not all(isinstance(k, str) and k for k in keys):
            raise ConfigError(f'{path}: write [ignore] entries as "com.apple.dock" = ["key", ...], with the quotes')
        if d not in domains:
            raise ConfigError(f"{path}: [ignore] has {d}, which is not in domains")
    return domains, [check_dotfile(f) for f in dotfiles], [p.removeprefix("~/").rstrip("/") for p in exclude], ignore


def dotfiles_in(root: Path, entry: str, exclude: list[str], skip: Path | None = None) -> list[str]:
    """The files one dotfiles entry stands for, relative to root: itself, or every file below it if it is a folder.

    Symlinks inside a folder are not followed. `skip` is a folder to leave out (the setup folder itself).
    """
    top = (root / entry).resolve()
    if holds_secrets(top.as_posix()):  # the entry itself may be a symlink, for example to ~/.ssh
        raise ConfigError(f"refusing {entry}: {top} usually contains secrets")
    if not (root / entry).is_dir():
        return [entry]
    found = []
    patterns = [*ALWAYS_EXCLUDED, *exclude]
    for base, dirs, files in os.walk(root / entry):
        keep = []
        for name in sorted(dirs + files):
            path = Path(base) / name
            rel = path.relative_to(root).as_posix()
            if any(fnmatch.fnmatchcase(name, p) or fnmatch.fnmatchcase(rel, p) for p in patterns):
                continue
            if path.is_symlink():
                print(f"skip: {path} is a symlink")
            elif holds_secrets(rel) or holds_secrets((top / path.relative_to(root / entry)).as_posix()):
                print(f"skip: {path} usually contains secrets")
            elif path.is_dir():
                if skip is None or path.resolve() != skip.resolve():
                    keep.append(name)
            elif path.is_file():
                found.append(rel)
        dirs[:] = keep
    return sorted(found)


def without_ignored(values: dict, patterns: list[str]) -> dict:
    return {k: v for k, v in values.items() if not any(fnmatch.fnmatchcase(k, p) for p in patterns)}


def parse_mas_list(output: str) -> dict[str, str]:
    """Turn `mas list` output ("497799835  Xcode  (15.0)") into {id: name}."""
    apps = {}
    for line in output.splitlines():
        m = re.match(r"^\s*(\d+)\s+(.+?)\s+\(.*\)\s*$", line)
        if m:
            apps[m.group(1)] = m.group(2)
    return apps


def read_mas_file(path: Path) -> dict[str, str]:
    apps = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            app_id, _, name = line.partition(" ")
            if app_id.isdigit():
                apps[app_id] = name
    return apps


def brewfile_lines(text: str) -> set[str]:
    return {ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")}


def dump_brewfile() -> str:
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "Brewfile"
        run(["brew", "bundle", "dump", "--file", str(dest), "--force", "--no-mas"])
        return dest.read_text()


def find_secret(data: bytes) -> str | None:
    """Where the first line that looks like a credential is and what it looks like, never the value itself."""
    for number, line in enumerate(data.decode(errors="replace").splitlines(), 1):
        for kind, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                return f"line {number} looks like {kind}"
    return None


def save(dest: Path, data: bytes, label: str, force: bool) -> None:
    """Write one captured file, unless it seems to hold a credential."""
    if not force and (found := find_secret(data)):
        kept = f"; {dest} from an earlier capture is unchanged" if dest.exists() else ""
        print(f"skip: {label} not saved, {found} (--force saves it anyway){kept}")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    print(f"captured {label}")


def export_defaults(domain: str) -> dict:
    return plistlib.loads(run(["defaults", "export", domain, "-"], text=False).stdout)


def available(tool: str) -> bool:
    if shutil.which(tool):
        return True
    print(f"skip: {tool} not found")
    return False


# --- commands ---------------------------------------------------------------

def cmd_init(folder: Path) -> int:
    folder.mkdir(parents=True, exist_ok=True)
    cfg = folder / CONFIG_NAME
    if cfg.exists():
        print(f"{cfg} already exists")
        return 0
    cfg.write_text(DEFAULT_CONFIG)
    print(f"wrote {cfg}; edit it, then run 'mac-twin capture {folder}'")
    return 0


def cmd_capture(folder: Path, only: set[str], force: bool = False) -> int:
    domains, dotfiles, exclude, ignore = load_config(folder)
    home = Path.home()
    if "brew" in only and available("brew"):
        save(folder / "Brewfile", dump_brewfile().encode(), "Brewfile", force)
    if "defaults" in only:
        for d in domains:
            out = run(["defaults", "export", d, "-"], text=False).stdout
            if d in ignore:
                out = plistlib.dumps(without_ignored(plistlib.loads(out), ignore[d]))
            save(folder / "defaults" / f"{d}.plist", out, f"defaults {d}", force)
    if "dotfiles" in only:
        for entry in dotfiles:
            here = dotfiles_in(home, entry, exclude, skip=folder)
            for rel in here:
                src = home / rel
                if not src.is_file():
                    print(f"skip: ~/{rel} is not a file")
                    continue
                save(folder / "dotfiles" / rel, src.read_bytes(), f"~/{rel}", force)
            if (home / entry).is_dir() and (folder / "dotfiles" / entry).is_dir():
                for rel in sorted(set(dotfiles_in(folder / "dotfiles", entry, exclude)) - set(here)):
                    print(f"note: {folder / 'dotfiles' / rel} is no longer on this Mac; delete it if you do not want it back")
    if "mas" in only and available("mas"):
        apps = parse_mas_list(run(["mas", "list"]).stdout)
        (folder / "mas.txt").write_text("".join(f"{i} {n}\n" for i, n in sorted(apps.items())))
        print(f"captured {len(apps)} App Store apps")
    return 0


def plan_apply(folder: Path, only: set[str], upgrade: bool = False) -> list[tuple[str, Callable[[], object]]]:
    """Work out what apply would change; return (description, action) pairs. Changes nothing."""
    domains, dotfiles, exclude, ignore = load_config(folder)
    home = Path.home()
    steps: list[tuple[str, Callable[[], object]]] = []
    backup_root = new_backup_root()
    brewfile = folder / "Brewfile"
    if "brew" in only and brewfile.is_file() and available("brew"):
        # Without --no-upgrade, brew bundle counts outdated packages as missing and install upgrades them all.
        mode = "--upgrade" if upgrade else "--no-upgrade"
        check = ["brew", "bundle", "check", "--file", str(brewfile), "--verbose"]
        # `brew bundle check` exits 1 and lists what is missing on stderr; that is the answer, not an error.
        res = run(check if upgrade else check + [mode], ok=(0, 1))
        if res.returncode == 0:
            print("brew: nothing to install or upgrade" if upgrade else "brew: nothing to install")
        else:
            # brew ends with a hint to run plain `brew bundle install`, which would upgrade outdated packages too.
            print("\n".join(ln for ln in (res.stdout + res.stderr).splitlines() if ln and "brew bundle install" not in ln))
            install = ["brew", "bundle", "install", "--file", str(brewfile), mode]
            steps.append((f"run brew bundle install {mode}", lambda: run(install)))
    if "defaults" in only:
        for d in domains:
            plist = folder / "defaults" / f"{d}.plist"
            if not plist.is_file():
                print(f"skip: {plist} missing")
                continue
            current = export_defaults(d)
            saved = plistlib.loads(plist.read_bytes())
            wanted = without_ignored(saved, ignore.get(d, []))
            if current | wanted == current:  # import merges, so extra keys here stay
                continue
            if wanted == saved:
                action = lambda d=d, plist=plist: import_defaults(d, plist, [], backup_root)
            else:  # captured before the key was ignored
                action = lambda d=d, wanted=wanted: import_values(d, wanted, [], backup_root)
            steps.append((f"import defaults {d}", action))
    if "dotfiles" in only:
        for rel in (rel for entry in dotfiles for rel in dotfiles_in(folder / "dotfiles", entry, exclude)):
            src = folder / "dotfiles" / rel
            dest = home / rel
            if not src.is_file():
                print(f"skip: {src} missing")
                continue
            if dest.is_file() and dest.read_bytes() == src.read_bytes():
                continue
            steps.append((f"write ~/{rel}", lambda rel=rel, src=src: write_dotfile(src, rel, backup_root)))
    if "mas" in only and (folder / "mas.txt").is_file() and available("mas"):
        installed = parse_mas_list(run(["mas", "list"]).stdout)
        for app_id, name in read_mas_file(folder / "mas.txt").items():
            if app_id not in installed:
                steps.append((f"install {name} ({app_id})", lambda app_id=app_id: run(["mas", "install", app_id])))
    return steps


def new_backup_root() -> Path:
    """A backup folder name not used yet, so a second run in the same second never overwrites a backup."""
    root, t = Path.home() / BACKUP_DIR, time.time()
    while (path := root / time.strftime("%Y%m%d-%H%M%S", time.localtime(t))).exists():
        t += 1
    return path


def write_dotfile(src: Path, rel: str, backup_root: Path) -> None:
    dest = Path.home() / rel
    if dest.exists():
        copy_file(dest, backup_root / rel)
    elif not dest.is_symlink():  # writing through a dangling link creates its target, not ~/rel
        copy_file(src, backup_root / RECORDS / "created" / rel)
    copy_file(src, dest)


def remove_dotfile(rel: str, backup_root: Path) -> None:
    copy_file(Path.home() / rel, backup_root / rel)
    (Path.home() / rel).unlink()


def copy_file(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)


def import_defaults(domain: str, plist: Path, remove: list[str], backup_root: Path) -> None:
    """Import plist into domain and delete the keys in `remove`, after recording how to undo both."""
    before = export_defaults(domain)
    values = plistlib.loads(plist.read_bytes())
    # `defaults import` merges: keys that are not in the plist stay as they are.
    after = {k: v for k, v in (before | values).items() if k not in remove}
    records = backup_root / RECORDS / "defaults"
    records.mkdir(parents=True, exist_ok=True)
    (records / f"{domain}.before.plist").write_bytes(plistlib.dumps(before))
    (records / f"{domain}.after.plist").write_bytes(plistlib.dumps(after))
    if values:
        run(["defaults", "import", domain, str(plist)])
    for key in remove:
        run(["defaults", "delete", domain, key])


def import_values(domain: str, values: dict, remove: list[str], backup_root: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        plist = Path(tmp) / "values.plist"
        plist.write_bytes(plistlib.dumps(values))
        import_defaults(domain, plist, remove, backup_root)


def run_steps(steps: list[tuple[str, Callable[[], object]]], dry_run: bool, yes: bool, verb: str) -> int:
    """Print the plan, ask once (unless --yes), then run every step."""
    for text, _ in steps:
        print(f"would {text}")
    if dry_run:
        return 0
    if not steps:
        print(f"nothing to {verb}")
        return 0
    if not yes:
        if not sys.stdin.isatty():
            sys.stdout.flush()  # keep the summary above the error when output is piped
            raise ConfigError(f"not asking for confirmation without a terminal; pass --yes to {verb}")
        try:
            answer = input(f"{verb} {len(steps)} change(s)? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("nothing changed")
            return 1
    for text, action in steps:
        action()
        print(text)
    if any(text.split()[1] == "defaults" for text, _ in steps):
        print("some defaults only take effect after logging out or restarting the app (e.g. killall Dock)")
    return 0


def cmd_apply(folder: Path, only: set[str], dry_run: bool, yes: bool, upgrade: bool = False) -> int:
    return run_steps(plan_apply(folder, only, upgrade), dry_run, yes, "apply")


def backup_files(folder: Path) -> list[str]:
    """Dotfile paths (relative to ~) inside one backup folder; symlinks and mac-twin's records are ignored."""
    paths = (p.relative_to(folder) for p in folder.rglob("*") if p.is_file() and not p.is_symlink())
    return sorted(p.as_posix() for p in paths if p.parts[0] != RECORDS)


def created_files(backup: Path) -> list[str]:
    return backup_files(backup / RECORDS / "created")


def backup_domains(backup: Path) -> list[str]:
    """Settings domains with a complete record in one backup folder."""
    records = backup / RECORDS / "defaults"
    names = sorted(p.name.removesuffix(".after.plist") for p in records.glob("*.after.plist"))
    return [n for n in names if DOMAIN_RE.match(n) and (records / f"{n}.before.plist").is_file()]


def describe_backup(backup: Path) -> str:
    parts = [f"{len(backup_files(backup))} file(s)"]
    if created := created_files(backup):
        parts.append(f"{len(created)} new file(s)")
    if domains := backup_domains(backup):
        parts.append(f"{len(domains)} settings domain(s)")
    return ", ".join(parts)


def plan_undo_defaults(backup: Path, domain: str) -> tuple[dict, list[str]]:
    """(values to put back, keys to delete) for the keys the backed up change touched; other keys are left alone."""
    records = backup / RECORDS / "defaults"
    before = plistlib.loads((records / f"{domain}.before.plist").read_bytes())
    after = plistlib.loads((records / f"{domain}.after.plist").read_bytes())
    current = export_defaults(domain)
    put_back = {k: v for k, v in before.items() if after.get(k) != v and current.get(k) != v}
    return put_back, sorted(k for k in after if k not in before and k in current)


def cmd_restore(name: str | None, dry_run: bool, yes: bool) -> int:
    root = Path.home() / BACKUP_DIR
    backups = sorted(d.name for d in root.iterdir() if d.is_dir() and BACKUP_NAME_RE.match(d.name)) if root.is_dir() else []
    if name is None:
        if not backups:
            print(f"no backups in ~/{BACKUP_DIR}")
            return 0
        for b in backups:
            print(f"{b}  {describe_backup(root / b)}")
        print(f"restore one with: mac-twin restore {backups[-1]}")
        return 0
    if name not in backups:
        raise ConfigError(f"no backup named {name!r} in ~/{BACKUP_DIR}; run 'mac-twin restore' to list them")
    src_root = root / name
    # Restoring overwrites files too, so the current versions get a backup of their own.
    backup_root = new_backup_root()
    steps: list[tuple[str, Callable[[], object]]] = []
    for rel in backup_files(src_root):
        check_dotfile(rel)  # a backup folder edited by hand must not write outside ~ or over credentials
        src, dest = src_root / rel, Path.home() / rel
        if dest.is_file() and dest.read_bytes() == src.read_bytes():
            continue
        steps.append((f"restore ~/{rel}", lambda rel=rel, src=src: write_dotfile(src, rel, backup_root)))
    for rel in created_files(src_root):
        check_dotfile(rel)
        written, dest = src_root / RECORDS / "created" / rel, Path.home() / rel
        if not dest.is_file():
            continue
        if dest.is_symlink() or dest.read_bytes() != written.read_bytes():
            print(f"keep ~/{rel}: it changed after mac-twin created it")
            continue
        steps.append((f"remove ~/{rel}", lambda rel=rel: remove_dotfile(rel, backup_root)))
    for d in backup_domains(src_root):
        put_back, remove = plan_undo_defaults(src_root, d)
        if put_back or remove:
            steps.append((f"restore defaults {d} ({len(put_back) + len(remove)} setting(s))",
                          lambda d=d, put_back=put_back, remove=remove: import_values(d, put_back, remove, backup_root)))
    if not steps:
        print(f"nothing left to restore from {name}")
        return 0
    return run_steps(steps, dry_run, yes, "restore")


def diff_dicts(a: dict, b: dict) -> list[str]:
    """Key-level differences between the saved plist (a) and this Mac (b)."""
    out = []
    for k in sorted(a.keys() | b.keys()):
        if k not in b:
            out.append(f"  + {k} = {a[k]!r}")
        elif k not in a:
            out.append(f"  - {k} = {b[k]!r}")
        elif a[k] != b[k]:
            out.append(f"  ~ {k}: {b[k]!r} -> {a[k]!r}")
    return out


def cmd_diff(folder: Path, only: set[str]) -> int:
    domains, dotfiles, exclude, ignore = load_config(folder)
    home = Path.home()
    changes = 0
    brewfile = folder / "Brewfile"
    if "brew" in only and brewfile.is_file() and available("brew"):
        here = brewfile_lines(dump_brewfile())
        saved = brewfile_lines(brewfile.read_text())
        for ln in sorted(saved - here):
            print(f"brew + {ln}")
        for ln in sorted(here - saved):
            print(f"brew - {ln}")
        changes += len(saved ^ here)
    if "defaults" in only:
        for d in domains:
            plist = folder / "defaults" / f"{d}.plist"
            if not plist.is_file():
                continue
            saved, current = (without_ignored(values, ignore.get(d, []))
                              for values in (plistlib.loads(plist.read_bytes()), export_defaults(d)))
            lines = diff_dicts(saved, current)
            if lines:
                print(f"defaults {d}:")
                print("\n".join(lines))
                changes += len(lines)
    if "dotfiles" in only:
        captured: list[str] = []
        for entry in dotfiles:
            in_folder = dotfiles_in(folder / "dotfiles", entry, exclude)
            if (folder / "dotfiles" / entry).is_dir() and (home / entry).is_dir():
                for rel in sorted(set(dotfiles_in(home, entry, exclude, skip=folder)) - set(in_folder)):
                    print(f"only on this Mac: ~/{rel}")
                    changes += 1
            captured += in_folder
        for rel in captured:
            src = folder / "dotfiles" / rel
            if not src.is_file():
                continue
            dest = home / rel
            mine = dest.read_text(errors="replace").splitlines(True) if dest.is_file() else []
            saved = src.read_text(errors="replace").splitlines(True)
            lines = list(difflib.unified_diff(mine, saved, f"~/{rel} (this Mac)", f"{rel} (saved)"))
            if lines:
                sys.stdout.writelines(lines)
                changes += 1
    if "mas" in only and (folder / "mas.txt").is_file() and available("mas"):
        installed = parse_mas_list(run(["mas", "list"]).stdout)
        for app_id, name in read_mas_file(folder / "mas.txt").items():
            if app_id not in installed:
                print(f"mas + {name} ({app_id})")
                changes += 1
    print(f"{changes} difference(s)")
    return 1 if changes else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mac-twin", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "capture", "apply", "diff"):
        p = sub.add_parser(name)
        p.add_argument("folder", type=Path)
        if name != "init":
            p.add_argument("--only", default=",".join(SECTIONS),
                           help=f"comma-separated sections: {','.join(SECTIONS)}")
        if name == "capture":
            p.add_argument("--force", action="store_true",
                           help="also save files that seem to contain a password, token or private key")
        if name == "apply":
            p.add_argument("--dry-run", action="store_true", help="print what would change, change nothing")
            p.add_argument("-y", "--yes", action="store_true", help="apply without asking for confirmation")
            p.add_argument("--upgrade", action="store_true",
                           help="also upgrade outdated brew packages (default: install missing ones only)")
    p = sub.add_parser("restore", help=f"undo an apply from ~/{BACKUP_DIR}; lists backups without a name")
    p.add_argument("backup", nargs="?", help="backup folder name, e.g. 20261204-140044")
    p.add_argument("--dry-run", action="store_true", help="print what would change, change nothing")
    p.add_argument("-y", "--yes", action="store_true", help="restore without asking for confirmation")
    args = parser.parse_args(argv)
    if args.command == "init":
        return cmd_init(args.folder)
    if args.command == "restore":
        try:
            return cmd_restore(args.backup, args.dry_run, args.yes)
        except ConfigError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    only = {s.strip() for s in args.only.split(",") if s.strip()}
    if unknown := only - set(SECTIONS):
        parser.error(f"unknown section(s): {', '.join(sorted(unknown))}")
    try:
        if args.command == "capture":
            return cmd_capture(args.folder, only, args.force)
        if args.command == "apply":
            return cmd_apply(args.folder, only, args.dry_run, args.yes, args.upgrade)
        return cmd_diff(args.folder, only)
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as e:
        err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        print(f"error: {' '.join(e.cmd)} failed: {err.strip()}", file=sys.stderr)
        return 2
