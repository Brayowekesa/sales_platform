#!/bin/bash
# One-time setup of a fresh Ubuntu 24.04 (or Debian 12/13) server for the shop. Safe to run again.
#
#   1. Make a server, log in as a user with sudo, and add your SSH key (ssh-copy-id you@server).
#   2. Copy this file there and run:   sudo bash server-setup.sh
#
# What it does:
#   - security updates now, and automatic security updates from now on
#   - firewall (ufw): only SSH, HTTP (80) and HTTPS (443 TCP + UDP) open
#   - fail2ban: blocks IPs that keep guessing SSH passwords
#   - SSH: keys only, no passwords, no root login - ONLY if your user already has a key, so you
#     can't lock yourself out (keep this session open until a new login works)
#   - Docker + Docker Compose (official Docker packages), and your user may run docker
#   - age + rclone (encrypted off-server backups), time zone Africa/Nairobi, 2 GB swap on small servers
#   - the /opt/shop folder for the code
# Set DRY_RUN=1 to only print what it would do.
set -euo pipefail

DRY_RUN=${DRY_RUN:-0}
TZ_NAME=${SHOP_TIMEZONE:-Africa/Nairobi}
APP_DIR=${APP_DIR:-/opt/shop}
OWNER=${SUDO_USER:-}

say()  { printf '\n\033[1;34m== %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m!! %s\033[0m\n' "$*"; }
run()  { if [ "$DRY_RUN" = 1 ]; then echo "+ $*"; else "$@"; fi; }
write_file() {   # write_file PATH MODE  (content on stdin)
  if [ "$DRY_RUN" = 1 ]; then echo "+ write $1:"; sed 's/^/    /'; else cat > "$1"; chmod "$2" "$1"; fi
}

if [ "$DRY_RUN" != 1 ] && [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo: sudo bash $0"; exit 1
fi
if [ -z "$OWNER" ] || [ "$OWNER" = root ]; then
  warn "Run this with sudo from your own (non-root) user, so SSH and Docker are set up for that user."
  [ "$DRY_RUN" = 1 ] || exit 1
  OWNER=${OWNER:-you}
fi
. /etc/os-release
case "${ID:-}" in ubuntu|debian) ;; *) echo "This script is for Ubuntu or Debian (found: ${ID:-unknown})."; exit 1 ;; esac
export DEBIAN_FRONTEND=noninteractive

say "Security updates and tools"
run apt-get update -q
run apt-get -y -q upgrade
run apt-get -y -q install ca-certificates curl gnupg git ufw fail2ban unattended-upgrades age rclone

say "Automatic security updates"
write_file /etc/apt/apt.conf.d/20auto-upgrades 644 <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
EOF

say "Time zone: $TZ_NAME"
run timedatectl set-timezone "$TZ_NAME"

say "Swap (helps small servers survive busy moments)"
mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$(swapon --show --noheadings | wc -l)" -eq 0 ] && [ "$mem_mb" -lt 4000 ]; then
  run fallocate -l 2G /swapfile
  run chmod 600 /swapfile
  run mkswap /swapfile
  run swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || { [ "$DRY_RUN" = 1 ] && echo "+ add /swapfile to /etc/fstab" || echo '/swapfile none swap sw 0 0' >> /etc/fstab; }
else
  echo "Not needed (swap already on, or ${mem_mb} MB memory)."
fi

say "Docker"
if ! command -v docker >/dev/null 2>&1; then
  run install -m 0755 -d /etc/apt/keyrings
  run sh -c "curl -fsSL https://download.docker.com/linux/$ID/gpg | gpg --dearmor --yes -o /etc/apt/keyrings/docker.gpg"
  run chmod a+r /etc/apt/keyrings/docker.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/$ID ${VERSION_CODENAME} stable" \
    | write_file /etc/apt/sources.list.d/docker.list 644
  run apt-get update -q
  run apt-get -y -q install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
else
  echo "Already installed: $(docker --version)"
fi
run systemctl enable --now docker
run usermod -aG docker "$OWNER"

say "Firewall: only SSH, HTTP and HTTPS"
ssh_port=$( (sshd -T 2>/dev/null || true) | awk '/^port / {print $2; exit}')
ssh_port=${ssh_port:-22}
run ufw default deny incoming
run ufw default allow outgoing
run ufw allow "$ssh_port/tcp" comment 'SSH'
run ufw allow 80/tcp comment 'HTTP (redirects to HTTPS)'
run ufw allow 443/tcp comment 'HTTPS'
run ufw allow 443/udp comment 'HTTPS (HTTP/3)'
run ufw --force enable
echo "Note: ports published by Docker skip ufw. Only Caddy publishes ports (80, 443); never add ports: to db or web."

say "fail2ban for SSH"
write_file /etc/fail2ban/jail.d/shop-sshd.local 644 <<EOF
[sshd]
enabled = true
port = $ssh_port
maxretry = 5
findtime = 10m
bantime = 1h
EOF
run systemctl enable fail2ban
run systemctl restart fail2ban

say "SSH: keys only"
owner_home=$(getent passwd "$OWNER" | cut -d: -f6 || true)
if [ -n "$owner_home" ] && [ -s "$owner_home/.ssh/authorized_keys" ]; then
  write_file /etc/ssh/sshd_config.d/10-shop-hardening.conf 644 <<'EOF'
# Added by deploy/server-setup.sh: log in with SSH keys only
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
MaxAuthTries 4
X11Forwarding no
EOF
  if [ "$DRY_RUN" = 1 ] || sshd -t; then
    run systemctl reload ssh 2>/dev/null || run systemctl reload sshd
    warn "Password logins are now off. Keep THIS window open and check that a new SSH login works."
  else
    warn "The SSH settings did not pass the check; removing them."
    rm -f /etc/ssh/sshd_config.d/10-shop-hardening.conf
  fi
else
  warn "$OWNER has no SSH key in ~/.ssh/authorized_keys, so password logins stay ON for now."
  warn "From your computer: ssh-copy-id $OWNER@this-server, check you can log in, then run this script again."
fi

say "Folder for the shop: $APP_DIR"
run mkdir -p "$APP_DIR"
run chown "$OWNER:$OWNER" "$APP_DIR"

say "Done. Next steps (as $OWNER, after logging out and in again so docker works without sudo):"
cat <<EOF
  cd $APP_DIR && git clone https://github.com/<your-account>/sales_platform.git .
  cp .env.example .env && nano .env        # DOMAIN, POSTGRES_PASSWORD, FLASK_SECRET_KEY, email ...
  docker compose up -d --build
  docker compose exec web flask --app app create-admin
  docker compose exec web flask --app app preflight
  crontab -e                               # add the lines from docs/GO_LIVE.md (backups, checks)
EOF
