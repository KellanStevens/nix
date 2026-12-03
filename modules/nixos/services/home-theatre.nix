{ config, pkgs, ... }:

let
  revision = "3a85452355cca612c0328ef968e9b5ea87256c75";
  source = builtins.fetchTarball {
    url = "https://codeload.github.com/DavidPullinger/home-theatre/tar.gz/${revision}";
    sha256 = "0xg18921cdkzrj18npjbsya3cy2w0b5gmjv7k4x8xsqmr25wr0dh";
  };
  user = "kellan.stevens";
  state = "/var/lib/home-theatre";
  data = "/mnt/home-server";
  environment = pkgs.runCommand "home-theatre-env-example" { } ''
    substitute ${source}/.env.example "$out" \
      --replace-fail "PGID=1000" "PGID=${toString config.ids.gids.users}" \
      --replace-fail "TZ=Etc/UTC" "TZ=Africa/Johannesburg"
  '';
in
{
  virtualisation.docker.enable = true;
  boot.kernelModules = [ "fuse" ];
  networking.firewall.allowedTCPPorts = [ 80 8096 ];
  networking.firewall.allowedUDPPorts = [ 7359 ];

  environment.etc."home-theatre/env.example".source = environment;
  systemd.tmpfiles.rules = [
    "d ${state} 0700 ${user} users -"
  ] ++ map (dir: "d ${data}${dir} 0755 ${user} users -") [
    "" "/decypharr" "/symlinks" "/media" "/media/movies" "/media/tv" "/cache"
  ];

  systemd.services.home-theatre = {
    description = "Home theatre media stack";
    wantedBy = [ "multi-user.target" ];
    requires = [ "docker.service" ];
    after = [ "docker.service" "network-online.target" ];
    wants = [ "network-online.target" ];
    unitConfig.RequiresMountsFor = "${data} ${state}";
    unitConfig.ConditionPathExists = "${state}/.env";
    path = [ config.virtualisation.docker.package pkgs.coreutils pkgs.util-linux pkgs.gnugrep ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      TimeoutStartSec = "30min";
      WorkingDirectory = state;
      User = user;
      Group = "users";
      SupplementaryGroups = [ "docker" ];
      ExecStop = "${config.virtualisation.docker.package}/bin/docker compose down";
    };
    script = ''
      findmnt -no PROPAGATION --target ${data} | grep -q '^shared' || {
        echo "Decypharr requires a shared mount at ${data}" >&2
        exit 1
      }
      install -m 644 ${source}/{Caddyfile,docker-compose.yml} .
      install -m 644 ${environment} .env.example
      install -d scripts templates
      install -m 644 ${source}/scripts/*.py scripts/
      install -m 644 ${source}/templates/*.json templates/
      for app in decypharr prowlarr radarr sonarr jellyfin seerr; do
        install -d "services/$app/config"
      done
      exec ${pkgs.python3}/bin/python3 scripts/bootstrap.py
    '';
  };
}
