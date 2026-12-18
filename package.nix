{ lib
, python3Packages
, wrapGAppsHook4
, gobject-introspection
, gtk4
, libadwaita
}:

python3Packages.buildPythonApplication {
  pname = "nix-packages-gui";
  version = "0.1.0";
  pyproject = true;

  src = lib.cleanSource ./.;

  build-system = [ python3Packages.setuptools ];

  nativeBuildInputs = [ wrapGAppsHook4 gobject-introspection ];
  buildInputs = [ gtk4 libadwaita ];

  dependencies = with python3Packages; [ pygobject3 brotli ijson ];

  nativeCheckInputs = [ python3Packages.pytestCheckHook ];

  # Wrap the Python scripts once, with both the Python and GApps environments.
  dontWrapGApps = true;
  preFixup = ''
    makeWrapperArgs+=("''${gappsWrapperArgs[@]}")
  '';

  postInstall = ''
    install -Dm644 data/io.github.matthewgibbs.NixPackages.desktop -t $out/share/applications
    install -Dm644 data/io.github.matthewgibbs.NixPackages.svg -t $out/share/icons/hicolor/scalable/apps
    install -Dm644 data/io.github.matthewgibbs.NixPackages.policy -t $out/share/polkit-1/actions
    substituteInPlace $out/share/polkit-1/actions/io.github.matthewgibbs.NixPackages.policy \
      --replace-fail "@helper@" "$out/bin/nix-packages-gui-helper"
  '';

  meta = {
    description = "Graphical package browser and installer for NixOS";
    homepage = "https://github.com/matthewgibbs/nixos-package-manager-gui";
    license = lib.licenses.gpl3Plus;
    mainProgram = "nix-packages-gui";
    platforms = lib.platforms.linux;
  };
}
