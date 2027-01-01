# mac-twin

[![CI](https://github.com/akincenk/mac-twin/actions/workflows/ci.yml/badge.svg)](https://github.com/akincenk/mac-twin/actions/workflows/ci.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/akincenk/mac-twin/badge)](https://scorecard.dev/viewer/?uri=github.com/akincenk/mac-twin)

A small command line tool that saves the setup of one Mac into a plain folder you can keep in git, and applies that folder on another Mac. It shows you what would change before it changes anything.

## Who it is for

People who set up more than one Mac (a new laptop, a work and a home machine, a reinstall) and want their Homebrew packages, a few system settings, their dotfiles and their App Store apps back without clicking through everything by hand.

## What it captures

| Section    | Saved as                     | Source                                   |
|------------|------------------------------|------------------------------------------|
| `brew`     | `Brewfile`                   | `brew bundle dump --no-mas`              |
| `defaults` | `defaults/<domain>.plist`    | `defaults export <domain> -` (XML plist) |
| `dotfiles` | `dotfiles/<path>`            | files and folders you list, relative to `~` |
| `mas`      | `mas.txt` (`<id> <name>`)    | `mas list`, if `mas` is installed        |

Current Homebrew writes more than formulae, casks and taps into a Brewfile: it also lists VS Code extensions, global npm packages, uv tools, and Go and Cargo packages when it finds them (seen with Homebrew 7.0; `brew bundle dump --help` shows what your version supports). `diff` and `apply` cover those entries too. To leave a kind out, set Homebrew's own switch when you capture and compare, for example `HOMEBREW_BUNDLE_DUMP_NO_NPM=1 mac-twin capture ~/my-mac`.

App Store apps live in their own file so you can skip them with `--only` on a Mac where you are not signed in to the App Store.

## Stack

Python 3.11+ standard library only (`argparse`, `tomllib`, `plistlib`, `difflib`, `subprocess`). Tests use pytest with a fake `brew`/`defaults`/`mas`, so they never touch the machine they run on. CI runs on GitHub Actions.

## Install

```sh
git clone https://github.com/akincenk/mac-twin.git
cd mac-twin
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

## Use

```sh
mac-twin init ~/my-mac          # writes ~/my-mac/mac-twin.toml
$EDITOR ~/my-mac/mac-twin.toml  # pick defaults domains and dotfiles
mac-twin capture ~/my-mac       # save this Mac into the folder
```

On the other Mac:

```sh
mac-twin diff ~/my-mac            # what differs; exit code 1 if anything does
mac-twin apply ~/my-mac --dry-run # what apply would do
mac-twin apply ~/my-mac           # show the same list, ask once, then do it
mac-twin apply ~/my-mac --only brew,dotfiles
mac-twin apply ~/my-mac --yes     # no question, for scripts
mac-twin apply ~/my-mac --upgrade # also upgrade outdated brew packages
```

`apply` lists only real changes: settings domains and dotfiles that already match are left alone. For Homebrew it installs only what is missing; packages that are installed but outdated stay as they are unless you pass `--upgrade`. Without a terminal (cron, CI, a pipe) it refuses to run unless you pass `--yes`. Answering anything but `y` changes nothing and exits 1.

To undo the settings and dotfiles of an `apply`:

```sh
mac-twin restore                            # list backups, oldest first
mac-twin restore 20261204-140044 --dry-run  # what would be put back
mac-twin restore 20261204-140044            # ask once, then undo it
```

`restore` puts back the dotfiles that `apply` overwrote, removes the ones it created (a file you edited since then is kept), and resets only the settings that `apply` changed. Homebrew packages and App Store apps stay installed. `restore` makes a backup of its own first, so it can be undone the same way.

`mac-twin.toml`:

```toml
domains = ["com.apple.dock", "com.apple.finder"]
dotfiles = [".zshrc", ".gitconfig", ".config/nvim"]
exclude = ["*.log", "cache", ".config/nvim/lazy-lock.json"]
```

Dotfile paths are relative to your home folder; a leading `~/` is fine (`~/.vimrc` and `.vimrc` mean the same file).

A folder in the list stands for every file below it. `exclude` leaves out files and folders by name or by path from `~`; `.git`, `.DS_Store` and symlinks inside the folder are always left out. Every file goes through the same credential checks as a single dotfile. When a file is gone from this Mac, `capture` tells you but does not delete the saved copy. `diff` lists files that exist only on this Mac, and `apply` leaves them alone. Only the content is saved, so a script in such a folder needs `chmod +x` again on a new Mac.

Many apps keep window positions and recent items among their settings, so `diff` is never quiet. List those keys per domain at the end of the file; `capture`, `diff` and `apply` then leave them alone. `*` matches anything, upper and lower case matter, and the domain needs the quotes:

```toml
[ignore]
"com.apple.finder" = ["FXRecentFolders", "NSWindow Frame *"]
```

## Safety

- Dotfile paths must stay inside your home folder. Absolute paths and `..` are rejected.
- Paths that usually hold credentials (`.ssh`, `.gnupg`, `.aws`, `.netrc`, `.npmrc`, `.pypirc`, `.kube`, Docker and GitHub CLI auth files) are refused.
- Before `apply` overwrites a dotfile or imports a settings domain it saves the old one in `~/.mac-twin-backup/<timestamp>/`.
- Commands are run without a shell, and defaults domain names are checked against a strict pattern.
- `capture` does not save a dotfile, settings export or Brewfile with a line that looks like a private key, an access token, a password or a URL with a password in it. It prints the line number and the kind, never the value. `--force` saves such files anyway. In settings exports only known token formats are recognised, not plain passwords.
- That check knows a small set of formats, so files can still contain secrets it missed, and personal data such as paths with your user name. Read the folder, or run a scanner such as `gitleaks dir ~/my-mac`, before you push it anywhere public.

## Develop

```sh
.venv/bin/pytest
.venv/bin/ruff check .
```

See [ROADMAP.md](ROADMAP.md) for planned work and [CONTRIBUTING.md](CONTRIBUTING.md) for how to send changes.

## License

MIT, see [LICENSE](LICENSE).
