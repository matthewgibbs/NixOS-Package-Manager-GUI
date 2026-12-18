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
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [ cfg.package ];
    # pkexec, used to apply system-wide changes, needs polkit. Linking the
    # app's polkit action makes the password prompt say what is happening.
    security.polkit.enable = true;
    environment.pathsToLink = [ "/share/polkit-1" ];
    # "Install for me" uses `nix profile`, which needs these features.
    nix.settings.experimental-features = [ "nix-command" "flakes" ];
  };
}
