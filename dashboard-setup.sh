#!/usr/bin/env bash
# One-time dashboard setup: HTTPS for your domain (Caddy) + Discord login settings.
# Run on the server:
#   bash <(curl -sL https://raw.githubusercontent.com/JustNextrix/decipher/main/dashboard-setup.sh)
set -euo pipefail

APP_DIR="$HOME/decipher"
ENV_FILE="$APP_DIR/.env"
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1

[ -f "$ENV_FILE" ] || { echo "Decipher isn't installed in $APP_DIR yet. Run install.sh first."; exit 1; }

read -rp "Dashboard domain (e.g. dash.example.com): " DOMAIN </dev/tty
DOMAIN="${DOMAIN#https://}"; DOMAIN="${DOMAIN#http://}"; DOMAIN="${DOMAIN%%/*}"
[ -n "$DOMAIN" ] || { echo "No domain given."; exit 1; }
read -rsp "Discord client secret (Developer Portal > OAuth2, hidden): " SECRET </dev/tty; echo
[ -n "$SECRET" ] || { echo "No secret given."; exit 1; }

MY_IP="$(curl -s -4 https://ifconfig.me || true)"
DNS_IP="$(getent ahostsv4 "$DOMAIN" | awk 'NR==1{print $1}' || true)"
if [ -n "$MY_IP" ] && [ "$MY_IP" != "$DNS_IP" ]; then
    echo
    echo "!! $DOMAIN points to '${DNS_IP:-nothing}', but this server is $MY_IP."
    echo "!! Add an A record: $DOMAIN -> $MY_IP (if you use Cloudflare, set it to 'DNS only', grey cloud)."
    echo "!! HTTPS will start working by itself once DNS is right. Continuing..."
    echo
fi

echo "==> Saving settings"
set_env() {  # replace or add KEY=value in .env
    if grep -q "^$1=" "$ENV_FILE"; then sed -i "s|^$1=.*|$1=$2|" "$ENV_FILE"; else echo "$1=$2" >> "$ENV_FILE"; fi
}
set_env DASHBOARD_URL "https://$DOMAIN"
set_env DISCORD_CLIENT_SECRET "$SECRET"
set_env DASHBOARD_PORT "8080"
chmod 600 "$ENV_FILE"

echo "==> Installing Caddy (automatic HTTPS)"
if ! command -v caddy >/dev/null; then
    sudo -E apt-get -o DPkg::Lock::Timeout=600 install -y -qq debian-keyring debian-archive-keyring apt-transport-https curl gnupg >/dev/null
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
    sudo -E apt-get -o DPkg::Lock::Timeout=600 update -qq
    sudo -E apt-get -o DPkg::Lock::Timeout=600 install -y -qq caddy >/dev/null
fi

sudo tee /etc/caddy/Caddyfile >/dev/null <<CADDY
$DOMAIN {
    encode gzip
    reverse_proxy 127.0.0.1:8080
}
CADDY
sudo systemctl enable caddy >/dev/null 2>&1
sudo systemctl restart caddy

echo "==> Restarting Decipher"
sudo systemctl restart decipher
sleep 4

echo
echo "Done. Two things left, both in the browser:"
echo "  1. Discord Developer Portal > your app > OAuth2 > Redirects > add:"
echo "       https://$DOMAIN/callback"
echo "  2. Google Cloud > VM instances > your VM > Edit > tick 'Allow HTTP traffic' and 'Allow HTTPS traffic' > Save"
echo
echo "Then open https://$DOMAIN"
