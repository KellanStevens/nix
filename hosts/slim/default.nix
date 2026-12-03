{ ... }:

{
  imports = [
    ./hardware-configuration.nix
    ../../modules/nixos/base.nix
    ../../modules/nixos/services/minecraft.nix
    ../../modules/nixos/services/home-theatre.nix
  ];

  networking.hostName = "slim";
}
