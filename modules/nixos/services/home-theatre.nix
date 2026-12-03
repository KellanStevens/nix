{ config, lib, pkgs, ... }:

let
  state = "/var/lib/home-theatre";
  data = "/mnt/home-server";
  user = "kellan.stevens";
  uid = toString config.users.users.${user}.uid;
  gid = toString config.ids.gids.users;
  apps = [ "radarr" "sonarr" "prowlarr" ];
  units = apps ++ [ "caddy" "jellyfin" "flaresolverr" "docker-decypharr" "docker-sightseerr" "queue-cleaner" ];
  services = map (name: "${name}.service") units;
  setup = "${pkgs.python3}/bin/python3 ${./home-theatre/setup.py}";
  dirs = [ "" "/cache" "/decypharr" "/symlinks" "/symlinks/sonarr" "/symlinks/radarr"
    "/media" "/media/movies" "/media/tv" ];
in
{
  services = lib.genAttrs apps (name: {
    enable = true;
    settings.server = { urlbase = "/${name}"; bindaddress = "127.0.0.1"; };
    settings.auth.method = "Forms";
    environmentFiles = [ "/run/home-theatre/${name}" ];
  } // lib.optionalAttrs (name != "prowlarr") { inherit user; group = "users"; }) // {
    flaresolverr.enable = true;
    jellyfin = { enable = true; inherit user; group = "users"; };
    caddy = {
      enable = true;
      virtualHosts.":80".extraConfig = ''
        reverse_proxy /jellyfin* 127.0.0.1:8096
        reverse_proxy /radarr* 127.0.0.1:7878
        reverse_proxy /sonarr* 127.0.0.1:8989
        reverse_proxy /prowlarr* 127.0.0.1:9696
        reverse_proxy /decypharr* 127.0.0.1:8282 {
          header_down Location ^/(login|register)?(\?.*)?$ /decypharr/$1$2
        }
        reverse_proxy 127.0.0.1:5055
      '';
    };
  };

  boot.kernelModules = [ "fuse" ];
  virtualisation.oci-containers = {
    backend = "docker";
    containers = {
      decypharr = {
        image = "cy01/blackhole:latest";
        environment = { PUID = uid; PGID = gid; TZ = config.time.timeZone; };
        volumes = [ "${state}/services/decypharr/config:/app" "${data}/cache:/cache" "${data}:${data}:rshared" ];
        extraOptions = [ "--network=host" "--device=/dev/fuse" "--cap-add=SYS_ADMIN" "--security-opt=apparmor:unconfined" ];
      };
      sightseerr = {
        image = "ghcr.io/davidpullinger/sightseerr:latest";
        user = "${uid}:${gid}";
        volumes = [ "${state}/services/seerr/config:/app/config" ];
        extraOptions = [ "--network=host" "--init" ];
      };
    };
  };

  networking.firewall.allowedTCPPorts = [ 80 8096 ];
  networking.firewall.allowedUDPPorts = [ 7359 ];
  systemd.tmpfiles.rules =
    map (dir: "d ${data}${dir} 0755 ${user} users -") dirs
    ++ map (dir: "d ${state}${dir} 0700 ${user} users -")
      [ "" "/services/decypharr/config" "/services/seerr/config" ];

  environment.etc."home-theatre/decypharr.json".source = ./home-theatre/decypharr.json;
  environment.etc."home-theatre/env.example".text = ''
    ADMIN_USER=admin
    ADMIN_PASSWORD=
    REAL_DEBRID_API_KEY=
    PUID=${uid}
    PGID=${gid}
    DATA_DIR=${data}
    METADATA_COUNTRY=ZA
    MAX_BITRATE_MBPS=25
    MIN_SEEDERS=5
    NTFY_URL=https://ntfy.sh
    NTFY_TOPIC=off
  '';

  systemd.services = lib.mkMerge [
    (lib.genAttrs units (_: {
      wantedBy = lib.mkForce [];
      partOf = [ "home-theatre.service" ];
      requires = [ "home-theatre-prepare.service" ];
      after = [ "home-theatre-prepare.service" ];
    }))
    {
      home-theatre-prepare = {
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          User = user;
          Group = "users";
          RuntimeDirectory = "home-theatre";
          RuntimeDirectoryMode = "0700";
          UMask = "0077";
          ExecStart = "${setup} prepare";
        };
        unitConfig.RequiresMountsFor = [ state data ];
      };
      home-theatre-mount = {
        requires = [ "docker-decypharr.service" ];
        after = [ "docker-decypharr.service" ];
        serviceConfig = { Type = "oneshot"; TimeoutStartSec = "5min"; RemainAfterExit = true; };
        script = ''
          until ${pkgs.util-linux}/bin/mountpoint -q ${data}/decypharr; do sleep 2; done
        '';
      };
      queue-cleaner.serviceConfig = {
        DynamicUser = true;
        EnvironmentFile = "/run/home-theatre/queue-cleaner";
        ExecStart = "${pkgs.python3}/bin/python3 -u ${./home-theatre/queue-cleaner.py}";
        Restart = "on-failure";
      };
      home-theatre = {
        wantedBy = [ "multi-user.target" ];
        # Start dependents only after credentials have been installed.
        unitConfig.ConditionPathExists = "${state}/.env";
        path = [ pkgs.systemd ];
        script = ''
          systemctl start ${lib.concatStringsSep " " services}
          exec ${setup} configure
        '';
        serviceConfig = { Type = "oneshot"; RemainAfterExit = true; TimeoutStartSec = "30min"; };
      };
    }
    (lib.genAttrs [ "jellyfin" "sonarr" "radarr" ] (_: {
      requires = [ "home-theatre-mount.service" ];
      after = [ "home-theatre-mount.service" ];
    }))
  ];
}
