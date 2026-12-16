{ ... }:

{
  imports = [
    ./hardware-configuration.nix
    ../../modules/nixos/base.nix
    ../../modules/nixos/services/home-theatre.nix
  ];

  networking.hostName = "slim";

  virtualisation.oci-containers.containers.music-assistant = {
    image = "ghcr.io/music-assistant/server:latest";
    volumes = [ "/var/lib/music-assistant:/data" ];
    extraOptions = [ "--network=host" ];
  };

  networking.firewall.interfaces.enp2s0 = {
    allowedTCPPorts = [ 8095 8097 8927 ]; # Web/API, audio streams and Sendspin
    allowedUDPPorts = [ 5353 ]; # mDNS discovery
  };
}
