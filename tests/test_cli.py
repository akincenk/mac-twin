import plistlib
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mac_twin import cli

MAS_LIST = "497799835  Xcode       (15.0)\n409183694  Keynote     (14.1)\n"


class FakeMac:
    """Stands in for brew, defaults and mas so tests never touch the real system."""

    def __init__(self):
        self.calls = []
        self.defaults = {"com.apple.dock": {"autohide": True, "tilesize": 48}}
        self.brewfile = 'tap "homebrew/core"\nbrew "git"\ncask "firefox"\n'
        self.mas = MAS_LIST
        self.bundle_check = (0, "")  # (exit code, stderr) for `brew bundle check`

    def run(self, cmd, text=True, ok=(0,)):
        self.calls.append(cmd)
        out = ""
        if cmd[:3] == ["brew", "bundle", "check"]:
            code, err = self.bundle_check
            if code not in ok:
                raise subprocess.CalledProcessError(code, cmd, "", err)
            return subprocess.CompletedProcess(cmd, code, "", err)
        if cmd[:3] == ["brew", "bundle", "dump"]:
            Path(cmd[cmd.index("--file") + 1]).write_text(self.brewfile)
        elif cmd[:2] == ["defaults", "export"]:
            out = plistlib.dumps(self.defaults.get(cmd[2], {}))
        elif cmd[:2] == ["defaults", "import"]:  # the real one merges, it does not replace the domain
            self.defaults.setdefault(cmd[2], {}).update(plistlib.loads(Path(cmd[3]).read_bytes()))
        elif cmd[:2] == ["defaults", "delete"]:
            del self.defaults[cmd[2]][cmd[3]]
        elif cmd == ["mas", "list"]:
            out = self.mas
        return subprocess.CompletedProcess(cmd, 0, out, "")


@pytest.fixture
def mac(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    fake = FakeMac()
    monkeypatch.setattr(cli, "run", fake.run)
    monkeypatch.setattr(cli.shutil, "which", lambda tool: f"/opt/homebrew/bin/{tool}")
    fake.home = home
    fake.folder = tmp_path / "setup"
    cli.main(["init", str(fake.folder)])
    (fake.folder / cli.CONFIG_NAME).write_text(
        'domains = ["com.apple.dock"]\ndotfiles = [".zshrc", ".config/git/ignore"]\n'
    )
    return fake


def test_capture_writes_everything(mac):
    (mac.home / ".zshrc").write_text("export EDITOR=vim\n")
    (mac.home / ".config/git").mkdir(parents=True)
    (mac.home / ".config/git/ignore").write_text(".DS_Store\n")

    assert cli.main(["capture", str(mac.folder)]) == 0

    f = mac.folder
    assert 'brew "git"' in (f / "Brewfile").read_text()
    [dump] = [c for c in mac.calls if c[:3] == ["brew", "bundle", "dump"]]
    assert dump[-2:] == ["--force", "--no-mas"]
    assert plistlib.loads((f / "defaults/com.apple.dock.plist").read_bytes())["tilesize"] == 48
    assert (f / "dotfiles/.zshrc").read_text() == "export EDITOR=vim\n"
    assert (f / "dotfiles/.config/git/ignore").read_text() == ".DS_Store\n"
    assert (f / "mas.txt").read_text() == "409183694 Keynote\n497799835 Xcode\n"


def test_capture_skips_missing_dotfile(mac, capsys):
    assert cli.main(["capture", str(mac.folder), "--only", "dotfiles"]) == 0
    assert "skip: ~/.zshrc is not a file" in capsys.readouterr().out


# Made up, and put together here so that secret scanners do not flag this file.
FAKE_TOKEN = "ghp_" + "a1B2" * 9


@pytest.mark.parametrize("line, kind", [
    ("-----BEGIN OPENSSH " + "PRIVATE KEY-----", "a private key"),
    (f"alias gh='GH={FAKE_TOKEN} gh'", "a GitHub token"),
    ("//registry.npmjs.org/:_authToken=npm_" + "a1B2" * 9, "an npm token"),
    ("aws_access_key_id = AKIA" + "A1B2" * 4, "an AWS access key"),
    ("export OPENAI=sk-" + "proj-a1B2" * 4, "an API key"),
    ("[url \"https://me:" + "hunter22@example.com/\"]", "a URL with a password"),
    ("export DB_PASSWORD=" + "'hunter22'", "a password or token"),
    ('"api_key": "' + 'hunter22"', "a password or token"),
])
def test_find_secret(line, kind):
    assert cli.find_secret(f"first\n{line}\n".encode()) == f"line 2 looks like {kind}"


@pytest.mark.parametrize("line", [
    "export GITHUB_TOKEN=$(gh auth token)",
    'export API_KEY="$WORK_API_KEY_2"',
    "export TOKEN=op://vault/item1/field",
    "password_command = security find-generic-password -s mail1",
    "secret=~/.config/key1.txt",
    "set tokens: 4096",
    "git clone https://github.com/akincenk/mac-twin.git",
    "git remote add o ssh://git@example.com:2222/repo.git",
    "url = https://user:$TOKEN@example.com/",
    "disk-image-tool-2026-with-a-long-name",
])
def test_find_secret_lets_references_pass(line):
    assert cli.find_secret(line.encode()) is None


@pytest.mark.parametrize("text", ["sk-", "token=", "://a:"])
def test_find_secret_is_fast_on_long_lines(text):
    start = time.perf_counter()
    assert cli.find_secret(text.encode() * 100_000) is None
    assert time.perf_counter() - start < 5  # unbounded look-aheads take far longer


def test_capture_skips_files_with_secrets(mac, capsys):
    (mac.home / ".zshrc").write_text(f"export EDITOR=vim\nexport GH={FAKE_TOKEN}\n")
    mac.defaults["com.apple.dock"]["sync"] = FAKE_TOKEN
    mac.brewfile += f'tap "me/tools", "https://me:{FAKE_TOKEN}@github.com/me/tools"\n'

    assert cli.main(["capture", str(mac.folder), "--only", "brew,defaults,dotfiles"]) == 0

    out = capsys.readouterr().out
    assert "skip: ~/.zshrc not saved, line 2 looks like a GitHub token (--force saves it anyway)\n" in out
    assert "skip: Brewfile not saved" in out and "skip: defaults com.apple.dock not saved" in out
    assert FAKE_TOKEN not in out
    assert [p.name for p in mac.folder.rglob("*") if p.is_file()] == [cli.CONFIG_NAME]

    assert cli.main(["capture", str(mac.folder), "--only", "brew,defaults,dotfiles", "--force"]) == 0
    assert FAKE_TOKEN in (mac.folder / "dotfiles/.zshrc").read_text()
    assert FAKE_TOKEN in (mac.folder / "Brewfile").read_text()
    assert (mac.folder / "defaults/com.apple.dock.plist").is_file()


def test_skipped_file_keeps_the_earlier_capture(mac, capsys):
    (mac.home / ".zshrc").write_text("old\n")
    assert cli.main(["capture", str(mac.folder), "--only", "dotfiles"]) == 0
    (mac.home / ".zshrc").write_text(f"GH={FAKE_TOKEN}\n")
    assert cli.main(["capture", str(mac.folder), "--only", "dotfiles"]) == 0
    assert "from an earlier capture is unchanged" in capsys.readouterr().out
    assert (mac.folder / "dotfiles/.zshrc").read_text() == "old\n"


def test_apply_dry_run_changes_nothing(mac, capsys):
    (mac.folder / "dotfiles").mkdir()
    (mac.folder / "dotfiles/.zshrc").write_text("new\n")
    (mac.home / ".zshrc").write_text("old\n")
    (mac.folder / "mas.txt").write_text("1111 Pages\n497799835 Xcode\n")

    assert cli.main(["apply", str(mac.folder), "--only", "dotfiles,mas", "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "would write ~/.zshrc" in out
    assert "would install Pages (1111)" in out
    assert "Xcode" not in out
    assert (mac.home / ".zshrc").read_text() == "old\n"
    assert ["mas", "install", "1111"] not in mac.calls


BUNDLE_MISSING = (
    "brew bundle can't satisfy your Brewfile's dependencies.\n"
    "→ Formula hello needs to be installed or updated.\n"
    "Satisfy missing dependencies with `brew bundle install`.\n"
)


def test_apply_dry_run_lists_missing_brew_packages(mac, capsys):
    (mac.folder / "Brewfile").write_text('brew "hello"\n')
    mac.bundle_check = (1, BUNDLE_MISSING)

    assert cli.main(["apply", str(mac.folder), "--only", "brew", "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "Formula hello needs to be installed" in out
    assert "would run brew bundle install --no-upgrade" in out
    assert "`brew bundle install`" not in out
    assert "nothing to install" not in out
    assert ["brew", "bundle", "check", "--file", str(mac.folder / "Brewfile"), "--verbose", "--no-upgrade"] in mac.calls
    assert not any(c[:3] == ["brew", "bundle", "install"] for c in mac.calls)


def test_apply_installs_missing_brew_packages_without_upgrading(mac, capsys):
    (mac.folder / "Brewfile").write_text('brew "hello"\n')
    mac.bundle_check = (1, BUNDLE_MISSING)

    assert cli.main(["apply", str(mac.folder), "--only", "brew", "--yes"]) == 0

    assert "run brew bundle install --no-upgrade" in capsys.readouterr().out
    assert ["brew", "bundle", "install", "--file", str(mac.folder / "Brewfile"), "--no-upgrade"] in mac.calls


def test_apply_upgrade_checks_and_upgrades_outdated(mac, capsys):
    (mac.folder / "Brewfile").write_text('brew "git"\n')
    mac.bundle_check = (1, "→ Formula git needs to be installed or updated.\n")

    assert cli.main(["apply", str(mac.folder), "--only", "brew", "--upgrade", "--yes"]) == 0

    brewfile = str(mac.folder / "Brewfile")
    assert "would run brew bundle install --upgrade" in capsys.readouterr().out
    assert ["brew", "bundle", "check", "--file", brewfile, "--verbose"] in mac.calls
    assert ["brew", "bundle", "install", "--file", brewfile, "--upgrade"] in mac.calls


def test_apply_dry_run_brew_satisfied(mac, capsys):
    (mac.folder / "Brewfile").write_text('brew "git"\n')
    assert cli.main(["apply", str(mac.folder), "--only", "brew", "--dry-run"]) == 0
    assert "brew: nothing to install" in capsys.readouterr().out


def test_apply_dry_run_brew_failure_is_an_error(mac, capsys):
    (mac.folder / "Brewfile").write_text('brew "git"\n')
    mac.bundle_check = (2, "Error: something broke")
    assert cli.main(["apply", str(mac.folder), "--only", "brew", "--dry-run"]) == 2
    assert "something broke" in capsys.readouterr().err


def test_run_allows_listed_exit_codes():
    exit_1 = [sys.executable, "-c", "import sys; sys.exit(1)"]
    assert cli.run(exit_1, ok=(0, 1)).returncode == 1
    with pytest.raises(subprocess.CalledProcessError):
        cli.run(exit_1)


def test_apply_backs_up_and_writes(mac):
    (mac.folder / "dotfiles").mkdir()
    (mac.folder / "dotfiles/.zshrc").write_text("new\n")
    (mac.home / ".zshrc").write_text("old\n")
    plist = mac.folder / "defaults/com.apple.dock.plist"
    plist.parent.mkdir()
    plist.write_bytes(plistlib.dumps({"autohide": False}))

    assert cli.main(["apply", str(mac.folder), "--only", "dotfiles,defaults", "--yes"]) == 0

    assert (mac.home / ".zshrc").read_text() == "new\n"
    backups = list((mac.home / ".mac-twin-backup").glob("*/.zshrc"))
    assert [b.read_text() for b in backups] == ["old\n"]
    assert ["defaults", "import", "com.apple.dock", str(plist)] in mac.calls


def save_dock(mac, values):
    plist = mac.folder / "defaults/com.apple.dock.plist"
    plist.parent.mkdir(exist_ok=True)
    plist.write_bytes(plistlib.dumps(values))
    return plist


def test_apply_skips_defaults_that_already_match(mac, capsys):
    save_dock(mac, {"tilesize": 48})  # the extra autohide key on this Mac is not something apply can change

    assert cli.main(["apply", str(mac.folder), "--only", "defaults", "--dry-run"]) == 0
    assert "com.apple.dock" not in capsys.readouterr().out

    assert cli.main(["apply", str(mac.folder), "--only", "defaults"]) == 0
    assert "nothing to apply" in capsys.readouterr().out
    assert not any(c[:2] == ["defaults", "import"] for c in mac.calls)


def stage_zshrc(mac):
    (mac.folder / "dotfiles").mkdir()
    (mac.folder / "dotfiles/.zshrc").write_text("new\n")
    (mac.home / ".zshrc").write_text("old\n")
    save_dock(mac, {"autohide": False})


@pytest.mark.parametrize("answer, code, zshrc", [("y", 0, "new\n"), ("n", 1, "old\n"), ("", 1, "old\n")])
def test_apply_asks_once(mac, monkeypatch, capsys, answer, code, zshrc):
    stage_zshrc(mac)
    prompts = []
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda msg: prompts.append(msg) or answer)

    assert cli.main(["apply", str(mac.folder), "--only", "dotfiles,defaults"]) == code

    assert prompts == ["apply 2 change(s)? [y/N] "]
    out = capsys.readouterr().out
    assert "would import defaults com.apple.dock\nwould write ~/.zshrc\n" in out
    assert (mac.home / ".zshrc").read_text() == zshrc
    assert any(c[:2] == ["defaults", "import"] for c in mac.calls) == (code == 0)


def test_apply_without_terminal_needs_yes(mac, monkeypatch, capsys):
    stage_zshrc(mac)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False, raising=False)

    assert cli.main(["apply", str(mac.folder), "--only", "dotfiles,defaults"]) == 2

    assert "--yes" in capsys.readouterr().err
    assert (mac.home / ".zshrc").read_text() == "old\n"
    assert not any(c[:2] == ["defaults", "import"] for c in mac.calls)


def test_diff_reports_changes(mac, capsys):
    (mac.folder / "Brewfile").write_text('tap "homebrew/core"\nbrew "git"\nbrew "jq"\n')
    plist = mac.folder / "defaults/com.apple.dock.plist"
    plist.parent.mkdir()
    plist.write_bytes(plistlib.dumps({"autohide": True, "tilesize": 64}))

    assert cli.main(["diff", str(mac.folder), "--only", "brew,defaults"]) == 1

    out = capsys.readouterr().out
    assert 'brew + brew "jq"' in out
    assert 'brew - cask "firefox"' in out
    assert "~ tilesize: 48 -> 64" in out
    assert "autohide" not in out


def test_diff_covers_the_other_entries_homebrew_writes(mac, capsys):
    (mac.folder / "Brewfile").write_text(mac.brewfile + 'vscode "example.theme"\nnpm "example-cli"\n')
    mac.brewfile += 'uv "example-tool"\n'

    assert cli.main(["diff", str(mac.folder), "--only", "brew"]) == 1

    out = capsys.readouterr().out
    assert 'brew + npm "example-cli"\nbrew + vscode "example.theme"\nbrew - uv "example-tool"\n' in out
    assert "3 difference(s)" in out


def test_diff_clean_returns_zero(mac):
    (mac.folder / "Brewfile").write_text(mac.brewfile)
    assert cli.main(["diff", str(mac.folder), "--only", "brew"]) == 0


def ignore(mac, line):
    (mac.folder / cli.CONFIG_NAME).write_text(f'domains = ["com.apple.dock"]\n[ignore]\n{line}\n')


def test_ignored_keys_are_not_captured_or_compared(mac, capsys):
    dock = mac.defaults["com.apple.dock"]
    dock.update({"recent-apps": ["a"], "NSWindow Frame main": "0 0 10 10"})
    ignore(mac, '"com.apple.dock" = ["recent-apps", "NSWindow Frame *"]')
    assert cli.main(["capture", str(mac.folder), "--only", "defaults"]) == 0
    saved = plistlib.loads((mac.folder / "defaults/com.apple.dock.plist").read_bytes())
    assert saved == {"autohide": True, "tilesize": 48}

    dock.update({"recent-apps": ["b"], "NSWindow Frame main": "5 5 10 10"})
    assert cli.main(["diff", str(mac.folder), "--only", "defaults"]) == 0
    dock["tilesize"] = 64
    capsys.readouterr()
    assert cli.main(["diff", str(mac.folder), "--only", "defaults"]) == 1
    assert capsys.readouterr().out == "defaults com.apple.dock:\n  ~ tilesize: 64 -> 48\n1 difference(s)\n"


def test_apply_leaves_ignored_keys_from_an_older_capture_alone(mac, capsys):
    dock = mac.defaults["com.apple.dock"]
    dock["recent-apps"] = ["old"]
    assert cli.main(["capture", str(mac.folder), "--only", "defaults"]) == 0
    dock["recent-apps"] = ["new"]
    ignore(mac, '"com.apple.dock" = ["recent-apps"]')
    assert cli.main(["diff", str(mac.folder), "--only", "defaults"]) == 0
    capsys.readouterr()
    assert cli.main(["apply", str(mac.folder), "--only", "defaults"]) == 0
    assert capsys.readouterr().out == "nothing to apply\n"

    dock["tilesize"] = 64
    assert cli.main(["apply", str(mac.folder), "--only", "defaults", "--yes"]) == 0
    assert dock == {"autohide": True, "tilesize": 48, "recent-apps": ["new"]}


@pytest.mark.parametrize("line, message", [
    ('com.apple.dock = ["a"]', "with the quotes"),
    ('"com.apple.dock" = "a"', "with the quotes"),
    ('"com.apple.dock" = [1]', "with the quotes"),
    ('"com.apple.finder" = ["a"]', "not in domains"),
])
def test_rejects_bad_ignore_table(mac, line, message, capsys):
    ignore(mac, line)
    assert cli.main(["diff", str(mac.folder)]) == 2
    assert message in capsys.readouterr().err


def test_dotfile_with_home_prefix(mac):
    (mac.folder / cli.CONFIG_NAME).write_text('dotfiles = ["~/.vimrc"]\n')
    (mac.home / ".vimrc").write_text("set number\n")
    assert cli.main(["capture", str(mac.folder), "--only", "dotfiles"]) == 0
    assert (mac.folder / "dotfiles/.vimrc").read_text() == "set number\n"


@pytest.mark.parametrize("entry", [
    "/etc/hosts", "../outside", ".ssh/id_ed25519", "~/.ssh/config", ".aws", ".netrc", "",
    ".mac-twin/created/x", "~", "~/", "~other/.zshrc", "~/~/.vimrc",
])
def test_rejects_unsafe_dotfiles(mac, entry, capsys):
    (mac.folder / cli.CONFIG_NAME).write_text(f'dotfiles = ["{entry}"]\n')
    assert cli.main(["capture", str(mac.folder)]) == 2
    assert "error:" in capsys.readouterr().err


@pytest.fixture
def nvim(mac):
    """A dotfile folder with things that must not be captured."""
    (mac.folder / cli.CONFIG_NAME).write_text(
        'dotfiles = [".config/"]\nexclude = ["*.log", "undo/", ".config/nvim/lazy-lock.json"]\n')
    for rel, text in {
        "nvim/init.lua": "vim.o.nu = true\n", "nvim/lua/keys.lua": "-- keys\n", "nvim/lazy-lock.json": "{}",
        "nvim/debug.log": "x", "nvim/undo/a": "x", "nvim/.git/config": "x", "nvim/.DS_Store": "x",
        "gh/hosts.yml": "x", "gh/config.yml": "editor: vim\n", "app/env": f"GH={FAKE_TOKEN}\n",
    }.items():
        path = mac.home / ".config" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (mac.home / ".ssh").mkdir()
    (mac.home / ".ssh/id").write_text("x")
    (mac.home / ".config/keys").symlink_to(mac.home / ".ssh")
    (mac.home / ".config/id").symlink_to(mac.home / ".ssh/id")
    return mac.home / ".config/nvim"


def captured(mac):
    root = mac.folder / "dotfiles/.config"
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def test_capture_folder(mac, nvim, capsys):
    assert cli.main(["capture", str(mac.folder), "--only", "dotfiles"]) == 0
    assert captured(mac) == ["gh/config.yml", "nvim/init.lua", "nvim/lua/keys.lua"]
    out = capsys.readouterr().out
    assert ".config/gh/hosts.yml usually contains secrets" in out and "~/.config/app/env not saved, line 1" in out
    assert "keys is a symlink" in out and "id is a symlink" in out and FAKE_TOKEN not in out

    (nvim / "lua/keys.lua").unlink()
    assert cli.main(["capture", str(mac.folder), "--only", "dotfiles"]) == 0
    assert "lua/keys.lua is no longer on this Mac" in capsys.readouterr().out
    assert "nvim/lua/keys.lua" in captured(mac)


def test_capture_folder_leaves_out_credential_files_at_any_depth(mac, nvim, capsys):
    for rel in ("old/.aws/credentials", "old/.SSH/id", "work/.netrc", "old/.Docker/config.json"):
        path = mac.home / ".config" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("machine x password hunter\n")
    assert cli.main(["capture", str(mac.folder), "--only", "dotfiles"]) == 0
    assert captured(mac) == ["gh/config.yml", "nvim/init.lua", "nvim/lua/keys.lua"]
    assert "old/.aws usually contains secrets" in capsys.readouterr().out


@pytest.mark.parametrize("entry", [".SSH", ".Aws/credentials", "innocent", "innocent/id", "work/.npmrc", "outside"])
def test_secret_folder_under_another_name_is_refused(mac, entry, capsys):
    (mac.home / ".ssh").mkdir()
    (mac.home / "innocent").symlink_to(mac.home / ".ssh")
    (mac.home.parent / "disk/.aws").mkdir(parents=True)
    (mac.home / "outside").symlink_to(mac.home.parent / "disk/.aws")
    (mac.folder / cli.CONFIG_NAME).write_text(f'dotfiles = ["{entry}"]\n')
    assert cli.main(["capture", str(mac.folder), "--only", "dotfiles"]) == 2
    assert "refusing" in capsys.readouterr().err


@pytest.mark.parametrize("real, entry", [(".docker", "whale"), ("stow/docker", ".docker")])
def test_symlinked_folder_is_checked_by_both_names(mac, real, entry):
    (mac.home / real).mkdir(parents=True)
    (mac.home / real / "config.json").write_text("{}")
    (mac.home / real / "daemon.json").write_text("{}")
    (mac.home / entry).symlink_to(mac.home / real)
    (mac.folder / cli.CONFIG_NAME).write_text(f'dotfiles = ["{entry}"]\n')
    assert cli.main(["capture", str(mac.folder), "--only", "dotfiles"]) == 0
    assert [p.name for p in (mac.folder / "dotfiles" / entry).iterdir()] == ["daemon.json"]


def test_capture_leaves_out_the_setup_folder_itself(mac, nvim):
    inside = mac.home / ".config/my-mac"
    inside.mkdir()
    (inside / cli.CONFIG_NAME).write_text('dotfiles = [".config"]\n')
    for _ in range(2):
        assert cli.main(["capture", str(inside), "--only", "dotfiles"]) == 0
    assert not (inside / "dotfiles/.config/my-mac").exists()


def test_diff_apply_and_restore_folder(mac, nvim, capsys):
    only = ["--only", "dotfiles"]
    cli.main(["capture", str(mac.folder), *only])
    (mac.home / ".config/app/env").unlink()
    assert cli.main(["diff", str(mac.folder), *only]) == 0

    (nvim / "init.lua").write_text("changed\n")
    (nvim / "lua/keys.lua").unlink()
    (nvim / "lua/new.lua").write_text("mine\n")
    capsys.readouterr()
    assert cli.main(["diff", str(mac.folder), *only]) == 1
    out = capsys.readouterr().out
    assert "only on this Mac: ~/.config/nvim/lua/new.lua\n" in out and "3 difference(s)" in out

    assert cli.main(["apply", str(mac.folder), *only, "--yes"]) == 0
    assert (nvim / "init.lua").read_text() == "vim.o.nu = true\n"
    assert (nvim / "lua/keys.lua").is_file() and (nvim / "lua/new.lua").read_text() == "mine\n"

    [backup] = [p.name for p in (mac.home / ".mac-twin-backup").iterdir()]
    assert cli.main(["restore", backup, "--yes"]) == 0
    assert (nvim / "init.lua").read_text() == "changed\n" and not (nvim / "lua/keys.lua").exists()


@pytest.mark.parametrize("value", ['"*.log"', '[1]', '[""]', '["/"]'])
def test_rejects_bad_exclude(mac, value, capsys):
    (mac.folder / cli.CONFIG_NAME).write_text(f"exclude = {value}\n")
    assert cli.main(["diff", str(mac.folder)]) == 2
    assert "exclude must be a list" in capsys.readouterr().err


def test_rejects_bad_domain(mac):
    (mac.folder / cli.CONFIG_NAME).write_text('domains = ["com.apple.dock; rm -rf ~"]\n')
    assert cli.main(["capture", str(mac.folder)]) == 2


def test_missing_config(tmp_path, capsys):
    assert cli.main(["capture", str(tmp_path)]) == 2
    assert "mac-twin init" in capsys.readouterr().err


def test_unknown_section(mac):
    with pytest.raises(SystemExit):
        cli.main(["capture", str(mac.folder), "--only", "brew,nope"])


def test_parse_mas_list_ignores_noise():
    assert cli.parse_mas_list(MAS_LIST + "No installed apps found\n") == {
        "497799835": "Xcode",
        "409183694": "Keynote",
    }


def make_backup(home, name, files):
    for rel, text in files.items():
        path = home / ".mac-twin-backup" / name / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def test_restore_lists_backups(mac, capsys):
    assert cli.main(["restore"]) == 0
    assert "no backups" in capsys.readouterr().out

    make_backup(mac.home, "20261201-090000", {".zshrc": "a\n"})
    make_backup(mac.home, "20261204-140044", {".zshrc": "b\n", ".config/git/ignore": "c\n"})
    (mac.home / ".mac-twin-backup/notes").mkdir()  # not a backup name, not listed

    assert cli.main(["restore"]) == 0
    out = capsys.readouterr().out
    assert "20261201-090000  1 file(s)\n20261204-140044  2 file(s)\n" in out
    assert "mac-twin restore 20261204-140044" in out
    assert "notes" not in out


def test_restore_puts_files_back_and_backs_up_current(mac, capsys):
    make_backup(mac.home, "20261204-140044", {".zshrc": "old\n", ".config/git/ignore": "same\n"})
    (mac.home / ".zshrc").write_text("new\n")
    (mac.home / ".config/git").mkdir(parents=True)
    (mac.home / ".config/git/ignore").write_text("same\n")

    assert cli.main(["restore", "20261204-140044", "--dry-run"]) == 0
    assert capsys.readouterr().out == "would restore ~/.zshrc\n"
    assert (mac.home / ".zshrc").read_text() == "new\n"

    assert cli.main(["restore", "20261204-140044", "--yes"]) == 0
    assert (mac.home / ".zshrc").read_text() == "old\n"
    saved = [p for p in (mac.home / ".mac-twin-backup").glob("*/.zshrc") if p.read_text() == "new\n"]
    assert len(saved) == 1 and saved[0].parent.name != "20261204-140044"

    assert cli.main(["restore", "20261204-140044"]) == 0
    assert "nothing left to restore from 20261204-140044" in capsys.readouterr().out


def test_restore_asks_without_yes(mac, monkeypatch, capsys):
    make_backup(mac.home, "20261204-140044", {".zshrc": "old\n"})
    (mac.home / ".zshrc").write_text("new\n")
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False, raising=False)
    assert cli.main(["restore", "20261204-140044"]) == 2
    assert "pass --yes to restore" in capsys.readouterr().err

    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda msg: "n")
    assert cli.main(["restore", "20261204-140044"]) == 1
    assert (mac.home / ".zshrc").read_text() == "new\n"


@pytest.mark.parametrize("name", ["20990101-000000", "../setup", "notes"])
def test_restore_unknown_backup(mac, name, capsys):
    (mac.home / ".mac-twin-backup/notes").mkdir(parents=True)
    assert cli.main(["restore", name]) == 2
    assert "no backup named" in capsys.readouterr().err


def test_restore_refuses_secret_paths(mac, capsys):
    make_backup(mac.home, "20261204-140044", {".ssh/config": "Host *\n"})
    assert cli.main(["restore", "20261204-140044", "--yes"]) == 2
    assert "secrets" in capsys.readouterr().err
    assert not (mac.home / ".ssh").exists()


def test_backup_folder_never_reused(mac, monkeypatch):
    monkeypatch.setattr(cli.time, "time", lambda: 1_800_000_000.0)
    first = cli.new_backup_root()
    first.mkdir(parents=True)
    second = cli.new_backup_root()
    assert second != first and cli.BACKUP_NAME_RE.match(second.name)


def backup_names(mac):
    return sorted(d.name for d in (mac.home / ".mac-twin-backup").iterdir())


def test_restore_undoes_defaults_import(mac, capsys):
    save_dock(mac, {"tilesize": 64, "orientation": "left"})
    assert cli.main(["apply", str(mac.folder), "--only", "defaults", "--yes"]) == 0
    dock = mac.defaults["com.apple.dock"]
    assert dock == {"autohide": True, "tilesize": 64, "orientation": "left"}
    dock["magnification"] = True  # set by the user after apply, so restore must leave it alone
    [backup] = backup_names(mac)

    capsys.readouterr()
    assert cli.main(["restore"]) == 0
    assert f"{backup}  0 file(s), 1 settings domain(s)" in capsys.readouterr().out
    assert cli.main(["restore", backup, "--dry-run"]) == 0
    assert capsys.readouterr().out == "would restore defaults com.apple.dock (2 setting(s))\n"
    assert dock["tilesize"] == 64

    assert cli.main(["restore", backup, "--yes"]) == 0
    assert dock == {"autohide": True, "tilesize": 48, "magnification": True}
    assert "logging out" in capsys.readouterr().out

    # restore can be undone too, including the key it deleted
    assert cli.main(["restore", backup_names(mac)[-1], "--yes"]) == 0
    assert dock == {"autohide": True, "tilesize": 64, "orientation": "left", "magnification": True}


def test_failed_import_leaves_a_backup(mac, monkeypatch):
    save_dock(mac, {"tilesize": 64})
    real = mac.run

    def fail_import(cmd, **kw):
        if cmd[:2] == ["defaults", "import"]:
            raise subprocess.CalledProcessError(1, cmd, "", "no")
        return real(cmd, **kw)

    monkeypatch.setattr(cli, "run", fail_import)
    assert cli.main(["apply", str(mac.folder), "--only", "defaults", "--yes"]) == 2
    [backup] = backup_names(mac)
    before = mac.home / ".mac-twin-backup" / backup / ".mac-twin/defaults/com.apple.dock.before.plist"
    assert plistlib.loads(before.read_bytes()) == {"autohide": True, "tilesize": 48}


def apply_new_ignore(mac):
    src = mac.folder / "dotfiles/.config/git/ignore"
    src.parent.mkdir(parents=True)
    src.write_text(".DS_Store\n")
    assert cli.main(["apply", str(mac.folder), "--only", "dotfiles", "--yes"]) == 0
    [backup] = backup_names(mac)
    return mac.home / ".config/git/ignore", backup


def test_restore_removes_files_apply_created(mac, capsys):
    ignore, backup = apply_new_ignore(mac)
    assert ignore.read_text() == ".DS_Store\n"

    capsys.readouterr()
    assert cli.main(["restore", backup, "--dry-run"]) == 0
    assert capsys.readouterr().out == "would remove ~/.config/git/ignore\n"
    assert ignore.exists()

    assert cli.main(["restore", backup, "--yes"]) == 0
    assert not ignore.exists()
    assert cli.main(["restore", backup_names(mac)[-1], "--yes"]) == 0
    assert ignore.read_text() == ".DS_Store\n"


def test_restore_keeps_created_file_edited_since(mac, capsys):
    ignore, backup = apply_new_ignore(mac)
    ignore.write_text(".DS_Store\n*.log\n")

    assert cli.main(["restore", backup, "--yes"]) == 0
    assert "keep ~/.config/git/ignore" in capsys.readouterr().out
    assert ignore.read_text() == ".DS_Store\n*.log\n"


def test_restore_never_removes_a_symlink(mac):
    ignore, backup = apply_new_ignore(mac)
    target = mac.home / "real-ignore"
    ignore.rename(target)
    ignore.symlink_to(target)

    assert cli.main(["restore", backup, "--yes"]) == 0
    assert ignore.is_symlink() and target.exists()


def test_restore_refuses_secret_path_in_created_record(mac):
    make_backup(mac.home, "20261204-140044", {".mac-twin/created/.ssh/config": "Host *\n"})
    (mac.home / ".ssh").mkdir()
    (mac.home / ".ssh/config").write_text("Host *\n")
    assert cli.main(["restore", "20261204-140044", "--yes"]) == 2
    assert (mac.home / ".ssh/config").exists()
