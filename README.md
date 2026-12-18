# Nix Packages

A graphical app for finding and installing software on NixOS, in the spirit of
KDE Discover and GNOME Software. Built with Python, GTK 4 and libadwaita.

![Explore page](docs/screenshots/explore.png)

## What it does

- **Search all of nixpkgs.** The first time it runs, the app downloads the
  official package list for your NixOS channel (`packages.json.br` from
  channels.nixos.org, about 10 MB) and indexes it locally. After that, searching
  more than 150,000 packages is instant and works offline.
- **Real app icons, screenshots and categories.** nixpkgs has no app metadata
  of its own, so the app borrows it from Flathub's public AppStream catalogue
  and matches about 1,650 desktop apps to their nixpkgs packages by name and
  homepage. The front page shows categories (Internet, Games, Graphics and so
  on), and icons and screenshots download in the background and are cached.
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
  their own Update button.
- **Watch progress.** Installs run one at a time in the background, with a
  percentage and download size read from Nix's machine-readable log
  (`--log-format internal-json`). The Activity button shows the full output.

| Search | Details |
| --- | --- |
| ![Search](docs/screenshots/search.png) | ![Details](docs/screenshots/details.png) |

| Installed, with updates |
| --- |
| ![Installed](docs/screenshots/installed.png) |

The app needs to reach `channels.nixos.org` (package list) and
`dl.flathub.org` (icons, screenshots and categories). Without Flathub it
still works, with coloured initials instead of icons and no categories.

Update badges compare your installed version with the downloaded package
list. If your system follows an older nixpkgs than the list, "Update" can
leave a package where it is until your system's nixpkgs moves on.

## Install

### With your flake-based NixOS configuration

```nix
# flake.nix
{
  inputs.nix-packages-gui.url = "github:matthewgibbs/nixos-package-manager-gui";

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
on the `nix-command` and `flakes` features that `nix profile` needs.

### Just try it

```sh
nix run github:matthewgibbs/nixos-package-manager-gui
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

Unfree packages installed system-wide need `nixpkgs.config.allowUnfree = true;`
in your configuration. For "just for me" installs the app sets
`NIXPKGS_ALLOW_UNFREE=1` for you after asking.

## Preferences

- **Install packages:** whether Install defaults to "Just for me" or "System-wide".
  You can also choose on each package's page.
- **Flake for "just for me" installs:** `nixpkgs` by default, which on NixOS
  follows your system's nixpkgs.
- **Channel:** which package list to search. Empty means it matches your system
  (for example `nixos-25.11`, or `nixos-unstable`).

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
| `src/nix_packages_gui/operations.py` | Background queue for install, remove and update jobs |

Package names are checked against a strict pattern before they are written to
a Nix file or passed to a command, so nothing else can be injected through the
helper.

## Development

```sh
nix develop path:.   # "path:" because Nix can't yet read SHA-256 git repos
python -m pytest              # unit tests
PYTHONPATH=src:$PYTHONPATH python -m nix_packages_gui
nix build path:.              # builds the package and runs the tests
```

## License

GPL-3.0-or-later
