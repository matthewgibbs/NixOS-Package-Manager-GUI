self:
{ config, lib, pkgs, ... }:

let
  cfg = config.programs.nix-packages-gui;
in
{
  options.programs.nix-packages-gui = {
    enable = lib.mkEnableOption "Nix Packages, a graphical package browser and installer";

    package = lib.mkOption {
      type = lib.types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
      defaultText = lib.literalExpression "nix-packages-gui.packages.\${system}.default";
      description = "The nix-packages-gui package to use.";
    };

    flatpak.enable = lib.mkEnableOption ''
      Flatpak, so Nix Packages can install apps from Flathub that nixpkgs
      doesn't have. This sets services.flatpak.enable'';

    updateNotifications.enable = lib.mkEnableOption ''
      a daily background check for package updates, for every user, which
      shows a desktop notification when updates are available'';
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [ cfg.package ];
    # pkexec, used to apply system-wide changes, needs polkit. Linking the
    # app's polkit action makes the password prompt say what is happening.
    security.polkit.enable = true;
    environment.pathsToLink = [ "/share/polkit-1" ];
    # "Install for me" uses `nix profile`, which needs these features.
    nix.settings.experimental-features = [ "nix-command" "flakes" ];

    services.flatpak.enable = lib.mkIf cfg.flatpak.enable true;
    # Flatpak needs a portal backend for file pickers and links in sandboxed apps.
    xdg.portal.enable = lib.mkIf cfg.flatpak.enable (lib.mkDefault true);

    systemd.user.services.nix-packages-gui-updates = lib.mkIf cfg.updateNotifications.enable {
      description = "Check for package updates (Nix Packages)";
      # nix, flatpak, home-manager and nixos-rebuild, wherever the system put them.
      path = [ config.nix.package "/run/current-system/sw" "/etc/profiles/per-user/%u" ];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${lib.getExe cfg.package} --check-updates";
      };
    };
    systemd.user.timers.nix-packages-gui-updates = lib.mkIf cfg.updateNotifications.enable {
      description = "Daily check for package updates (Nix Packages)";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "daily";
        Persistent = true;
        RandomizedDelaySec = "1h";
      };
    };
  };
}
