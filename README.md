# How to install this Nix configuration

This guide installs a NixOS configuration on a NixOS computer or one of the
Apple Silicon Mac configurations:

| Configuration    | Machine                 | Host module              |
| ---------------- | ----------------------- | ------------------------ |
| `domkop`         | Asus mini PC (headless) | `hosts/domkop`           |
| `slim`           | Dell Vostro             | `hosts/slim`             |
| `TL-FW21FX96ND`  | Work Mac                | `hosts/macos/work`       |
| `macbook-pro`    | Personal Mac            | `hosts/macos/personal`   |

Both NixOS hosts share `modules/nixos/base.nix`. Home Assistant, Stremio,
Traefik and UniFi live in `modules/nixos/homelab.nix`, which only `domkop`
imports.

Both Macs share `hosts/macos/common.nix`, `modules/macos/homebrew` and
`modules/home`. Machine-specific apps go in `modules/macos/homebrew/work.nix`
or `personal.nix`, and machine-specific aliases go in
`modules/home/macos/work.nix` or `personal.nix`.

## Set up NixOS

Start from the NixOS installer. Partition the disks and mount the target system
at `/mnt`. Mount the EFI system partition at `/mnt/boot/efi` because this
configuration uses that path.

Generate the hardware configuration:

```sh
sudo nixos-generate-config --root /mnt
```

The repository is private. Open a shell with Git and the GitHub CLI, then sign
in to GitHub:

```sh
nix-shell -p git gh
gh auth login
```

Clone the repository into the target home directory:

```sh
gh repo clone KellanStevens/nix /tmp/nix
sudo mkdir -p /mnt/home/kellan.stevens
sudo mv /tmp/nix /mnt/home/kellan.stevens/nix
```

Replace the existing hardware configuration with the configuration generated
for the new computer:

```sh
sudo cp /mnt/etc/nixos/hardware-configuration.nix \
  /mnt/home/kellan.stevens/nix/hosts/domkop/hardware-configuration.nix
```

Install NixOS:

```sh
sudo nixos-install --flake /mnt/home/kellan.stevens/nix#domkop
```

Set the password for the configured user and correct the repository ownership:

```sh
sudo nixos-enter --root /mnt -c 'passwd kellan.stevens'
sudo chown -R 1000:100 /mnt/home/kellan.stevens
```

Reboot into the installed system:

```sh
sudo reboot
```

Open a terminal and verify the configuration:

```sh
nix-rebuild
```

## Set up macOS

Use the `kellan.stevens` macOS account on an Apple Silicon Mac.

Install the Apple command-line tools:

```sh
xcode-select --install
```

Install [Determinate Nix](https://manual.determinate.systems/installation/):

```sh
curl -fsSL https://install.determinate.systems/nix | sh -s -- install
```

Open a new terminal after the installer finishes.

Install [Homebrew](https://brew.sh/) and load it into the current shell:

```sh
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
eval "$(/opt/homebrew/bin/brew shellenv)"
```

Install the GitHub CLI, sign in, and clone the private repository:

```sh
brew install gh
gh auth login
gh repo clone KellanStevens/nix ~/nix
cd ~/nix
```

Move the existing system files aside before the first nix-darwin activation.
Skip any file that does not exist:

```sh
sudo mv /etc/bashrc /etc/bashrc.before-nix-darwin
sudo mv /etc/zshrc /etc/zshrc.before-nix-darwin
sudo mv /etc/pam.d/sudo_local /etc/pam.d/sudo_local.before-nix-darwin
```

Run the first activation, replacing `TL-FW21FX96ND` with `macbook-pro` on
the personal Mac:

```sh
sudo -H nix run github:nix-darwin/nix-darwin/nix-darwin-26.05#darwin-rebuild \
  -- switch --flake ~/nix#TL-FW21FX96ND
```

Open a new terminal and verify the configuration:

```sh
nix-rebuild
```

> [!WARNING]
> The macOS activation removes Homebrew formulae and casks that are not listed
> in `modules/macos/homebrew` (shared plus that Mac's `work.nix` or
> `personal.nix`).

### Home theatre on slim

The `home-theatre` systemd unit runs the upstream Docker Compose stack. Nix
pins the Compose definitions, Caddy routes and bootstrap script. Container
images use the upstream tags. This configuration uses CPU transcoding.

From this checkout, activate the host configuration and prepare the private
environment file once:

```sh
sudo nixos-rebuild switch --flake .#slim
install -m 600 /etc/home-theatre/env.example /var/lib/home-theatre/.env
```

Set `ADMIN_PASSWORD` and `REAL_DEBRID_API_KEY` in that file. Keep the supplied
user, group and data path. Bootstrap generates the application API keys.
Run `sudo systemctl start home-theatre` and follow setup with
`journalctl -fu home-theatre`. Open `http://slim/` for Sightseerr or
`http://slim:8096` for Jellyfin. The unit starts automatically on subsequent
boots. Application settings live in `/var/lib/home-theatre/services`, and
media links and the streaming cache live under `/mnt/home-server`.
