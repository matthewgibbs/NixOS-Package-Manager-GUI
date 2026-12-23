# Nix Packages

A graphical app for finding and installing software on NixOS, in the spirit of
KDE Discover and GNOME Software. Built with Python, GTK 4 and libadwaita.

![Explore page](docs/screenshots/explore.png)

## What it does

- **Search all of nixpkgs.** The first time it runs, the app downloads the
  official package list for your NixOS channel (`packages.json.br` from
  channels.nixos.org, about 10 MB) and indexes it locally. After that, searching
  more than 150,000 packages is instant and works offline. You can search by
  command too: `rg` finds ripgrep. The list refreshes in the background once a day.
- **Real app icons, screenshots and categories.** nixpkgs has no app metadata
  of its own, so the app borrows it from Flathub's public AppStream catalogue
  and matches about 1,650 desktop apps to their nixpkgs packages by name and
  homepage. The front page shows categories (Internet, Games, Graphics and so
  on), best rated first, and icons and screenshots download in the background and are cached.
- **See the details.** Description, version, license, homepage, maintainers,
  the nixpkgs source file, and a ready-to-copy `nix run` command to try it first.
  Unfree, insecure, broken and unsupported packages are clearly flagged.
- **Install just for you.** Uses `nix profile add nixpkgs#<package>`. No
  password, and it is available straight away.
- **Install system-wide.** Adds the package to a small NixOS module,
  `/etc/nixos/nix-packages-gui.nix`, and runs `nixos-rebuild switch` after
  asking for your password. If the rebuild fails, the previous package list is
  put back automatically.
- **Manage what is installed.** The Installed page lists both, with remove
  buttons, "Update all" (`nix profile upgrade --all`) and "Update system".
  Packages with a newer version in the package list get an update badge and
  their own Update button. Packages from your own NixOS or Home Manager
  configuration are listed too, for information.
- **Watch progress.** Installs run one at a time in the background, with a
  percentage and download size read from Nix's machine-readable log
  (`--log-format internal-json`). The Activity button shows the full output.
- **Try before you install.** "Try It" builds the package without adding it to
  any profile, then opens the app, or a terminal with the command on its PATH.
  Garbage collection removes it again later.
- **Include additional config.** Some programs need more than their files on
  NixOS. Steam wants `programs.steam.enable` for its libraries and firewall
  ports, and Docker needs its service. Their pages offer those NixOS options as
  switches, taken from NixOS's own option list, and write them to the same file
  as system-wide packages. For Docker, Wireshark, VirtualBox and virt-manager it
  can also add you to the group they need.
- **Preview before you change anything.** Install and Update first show the
  download size, the disk space needed and which versions change. You don't have
  to wait for the preview, and Preferences can turn it off.
- **Cancel.** Stop a running install or update from its page or from Activity.
  A system rebuild can be cancelled until NixOS starts switching to the new
  system.
- **Install with Home Manager.** If `home-manager` is installed, packages can go
  into `~/.config/home-manager/nix-packages-gui.nix` (`home.packages`), followed
  by `home-manager switch`. A failed switch puts the old list back.
- **Flake-based configurations.** System-wide installs work with a classic
  `/etc/nixos` or a flake in any folder (Preferences): with a `flake.nix` the app
  runs `nixos-rebuild switch --flake DIR#HOST` and adds its file to git.
- **Unfree software, handled.** Installing Steam or Chrome system-wide or with
  Home Manager offers to allow just that package (with
  `nixpkgs.config.allowUnfreePredicate` in the app's own file) or all unfree
  software.
- **Stable or unstable per package.** "Just for me" installs can come from the
  default nixpkgs, the latest stable release or `nixos-unstable`, and the page
  shows that version first.
- **Ratings and reviews.** Star ratings and reviews from the Open Desktop
  Ratings Service (odrs.gnome.org), the same service GNOME Software and KDE
  Discover use.
- **History and rollback.** The History page lists every version of your
  profile (with what changed), Home Manager generations and NixOS system
  generations. "Restore" switches back in one click.
- **Free up space.** Shows how full the disk holding `/nix/store` is, and runs
  `nix-collect-garbage`, optionally deleting versions older than 30 days.
- **Update notifications.** A daily background check (a systemd user timer,
  switched on in Preferences or by the NixOS module) shows a notification when
  updates are available.
- **Flatpak alongside Nix.** Flathub apps that nixpkgs doesn't have appear in
  search and categories with a Flatpak badge, and install with
  `flatpak install --user` (needs `services.flatpak.enable = true;`).

| Search | Details |
| --- | --- |
| ![Search](docs/screenshots/search.png) | ![Details](docs/screenshots/details.png) |

| Installed, with updates | History and rollback |
| --- | --- |
| ![Installed](docs/screenshots/installed.png) | ![History](docs/screenshots/history.png) |

| Include additional config | Preview before installing |
| --- | --- |
| ![Additional config](docs/screenshots/additional-config.png) | ![Preview](docs/screenshots/preview.png) |

| Ratings and reviews | Flathub apps nixpkgs lacks |
| --- | --- |
| ![Reviews](docs/screenshots/reviews.png) | ![Flatpak](docs/screenshots/flatpak.png) |

The app needs to reach `channels.nixos.org` (package list) and
`dl.flathub.org` (icons, screenshots and categories), and `odrs.gnome.org`
(ratings and reviews). Without Flathub it still works, with coloured initials
instead of icons and no categories; without ODRS there are simply no stars.

Update badges compare your installed version with the downloaded package
list. If your system follows an older nixpkgs than the list, "Update" can
leave a package where it is until your system's nixpkgs moves on. The app
notices when that happens, says so, and stops offering that version until you
update the system.

## Install

### With the install script

The script clones this repository, builds the app with Nix and adds it to your
user profile (`nix profile`). It needs Nix and nothing else: no root, and it
works whether or not flakes are switched on in your `nix.conf`.

```sh
curl -fsSL https://raw.githubusercontent.com/matthewgibbs/nixos-package-manager-gui/main/install.sh | bash
```

Or from a clone:

```sh
./install.sh                     # install or update from main
./install.sh --branch my-branch  # install another branch
./install.sh --uninstall         # remove it from your profile
```

The clone is kept in `~/.local/share/nix-packages-gui/source` (change it with
`--dir`), and running the script again pulls and reinstalls. Because this
repository uses SHA-256 git objects, which Nix can't read yet, the script builds
from a `path:` flake. It also needs git 2.29 or newer, and borrows one from
nixpkgs if yours is older.

The module below gives a fuller setup (the polkit prompt's text, update
notifications and Flatpak), so prefer it if your system is configured with a
flake.

### With your flake-based NixOS configuration

```nix
# flake.nix
{
  # Not "github:...": this repository uses SHA-256 git objects, which Nix can't read yet.
  inputs.nix-packages-gui.url = "https://github.com/matthewgibbs/nixos-package-manager-gui/archive/main.tar.gz";

  outputs = { nixpkgs, nix-packages-gui, ... }: {
    nixosConfigurations.my-machine = nixpkgs.lib.nixosSystem {
      modules = [
        ./configuration.nix
        nix-packages-gui.nixosModules.default
        { programs.nix-packages-gui.enable = true; }
      ];
    };
  };
}
```

The module installs the app, enables polkit (for the password prompt) and turns
on the `nix-command` and `flakes` features that `nix profile` needs. Two more
options are off by default:

```nix
programs.nix-packages-gui.flatpak.enable = true;             # install Flathub apps nixpkgs lacks
programs.nix-packages-gui.updateNotifications.enable = true; # daily update check for every user
```

### Just try it

```sh
nix run https://github.com/matthewgibbs/nixos-package-manager-gui/archive/main.tar.gz
```

## Setting up system-wide installs

System-wide installs are written to `/etc/nixos/nix-packages-gui.nix`. Your
configuration has to import that file once. Install one package system-wide so
the file exists, then add it to your imports:

```nix
# configuration.nix
{
  imports = [
    ./hardware-configuration.nix
    ./nix-packages-gui.nix
  ];
}
```

or, with flakes, add `./nix-packages-gui.nix` to the `modules` list. The app
shows a banner with these steps until it finds the import. If `/etc/nixos` is a
git repository, the app runs `git add --intent-to-add` on the file so your flake
can see it.

If your configuration lives somewhere else, such as a flake in
`~/nixos-config`, set the folder (and the flake's host name, if it isn't this
computer's) in Preferences. The folder must belong to you or root.

Unfree packages installed system-wide or with Home Manager are allowed by name
in the app's own file when you agree to it. If your configuration also sets
`allowUnfreePredicate`, choose "Allow All Unfree" instead, since only one
predicate can be in effect. For "just for me" installs the app sets
`NIXPKGS_ALLOW_UNFREE=1` for you.

Home Manager works the same way: import `./nix-packages-gui.nix` from your
`home.nix`.

## Preferences

- **Install packages:** whether Install defaults to "Just for me", "Home Manager"
  or "System-wide". You can also choose on each package's page.
- **Preview changes:** show the download size and version changes before
  installing or updating.
- **Show apps from Flathub:** list Flathub apps that nixpkgs doesn't have.
- **NixOS configuration folder and flake host name**, and the **Home Manager
  folder**.
- **Check for updates in the background:** writes and enables a systemd user
  timer that runs `nix-packages-gui --check-updates` once a day.
- **Flake for "just for me" installs:** `nixpkgs` by default, which on NixOS
  follows your system's nixpkgs.
- **Channel:** which package list to search. Empty means it matches your system
  (for example `nixos-25.11`, or `nixos-unstable`).
- **Refresh automatically:** once a day, in the background, but not on a
  metered connection.

## How it works

| File | Purpose |
| --- | --- |
| `src/nix_packages_gui/catalog.py` | Downloads and streams `packages.json.br` into SQLite, and ranks search results |
| `src/nix_packages_gui/appstream.py` | Reads Flathub's AppStream catalogue and matches apps to nixpkgs packages |
| `src/nix_packages_gui/images.py` | Background download and disk cache for icons and screenshots |
| `src/nix_packages_gui/progress.py` | Turns Nix's internal-json log into a progress percentage |
| `src/nix_packages_gui/backends.py` | `nix profile` installs, and reading/writing the managed NixOS module |
| `src/nix_packages_gui/helper.py` | The small root helper run through `pkexec`: writes the module, rebuilds, rolls back on failure |
| `src/nix_packages_gui/window.py` | The GTK 4 / libadwaita interface |
| `src/nix_packages_gui/pages.py` | The History page, clean-up dialog, and ratings and reviews |
| `src/nix_packages_gui/options.py` | Matches NixOS options to packages, for "Include additional config" |
| `src/nix_packages_gui/inventory.py` | Lists packages from the user's own configuration |
| `src/nix_packages_gui/preview.py` | Works out downloads and version changes with `--dry-run` |
| `src/nix_packages_gui/dialogs.py` | The preview dialog and the additional config switches |
| `src/nix_packages_gui/history.py` | Profile versions and system and Home Manager generations, garbage collection |
| `src/nix_packages_gui/flatpak.py` | Installing, updating and removing Flatpak apps from Flathub |
| `src/nix_packages_gui/odrs.py` | Ratings and reviews from odrs.gnome.org |
| `src/nix_packages_gui/trying.py` | "Try It": run a built package, or open a terminal with it |
| `src/nix_packages_gui/updates.py` | Finding updates, the `--check-updates` mode and its systemd timer |
| `src/nix_packages_gui/operations.py` | Background queue for install, remove and update jobs |

Package names are checked against a strict pattern before they are written to
a Nix file or passed to a command, so nothing else can be injected through the
helper. Additional config is limited to on/off options under `programs`,
`services`, `virtualisation` and `hardware`, and to adding yourself to a short
list of groups.

## Development

```sh
nix develop path:.   # "path:" because Nix can't yet read SHA-256 git repos
python -m pytest              # unit tests
PYTHONPATH=src:$PYTHONPATH python -m nix_packages_gui
nix build path:.              # builds the package and runs the tests
```

Every pull request runs the tests and builds the package on GitHub Actions.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
