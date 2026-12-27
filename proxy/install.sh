#!/bin/bash
# Installs, updates or removes the CoolerControl proxy.
#   sudo ./install.sh --ha-ip ADDRESS   install, or update an existing installation
#   sudo ./install.sh --uninstall       remove everything, including keys
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

die() { echo "$*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "Run this with sudo."

lib=/usr/local/lib/cc-proxy
etc=/etc/cc-proxy

if [[ ${1:-} == --uninstall ]]; then
    systemctl disable --now cc-proxy.service cc-proxy-writer.service 2>/dev/null || true
    rm -rf "$lib" "$etc" /var/lib/cc-proxy /var/lib/cc-proxy-writer \
        /etc/systemd/system/cc-proxy.service /etc/systemd/system/cc-proxy-writer.service \
        /etc/systemd/system/cc-proxy.service.d /usr/local/bin/ccproxyctl
    systemctl daemon-reload
    for name in cc-proxy cc-proxy-writer; do
        if id "$name" &>/dev/null; then userdel "$name"; fi
        if getent group "$name" >/dev/null; then groupdel "$name"; fi
    done
    echo "Removed. Now delete the proxy's tokens in CoolerControl."
    exit 0
fi

[[ ${1:-} == --ha-ip && -n ${2:-} ]] || die "Usage: sudo ./install.sh --ha-ip ADDRESS | --uninstall"
ha_ip=$2

python=$(PATH=/usr/bin:/bin command -v python3) || die "python3 is missing."
"$python" -c 'import sys; sys.exit(sys.version_info < (3, 13))' ||
    die "The proxy needs Python 3.13 or newer. This is $("$python" --version)."
"$python" -c 'import ipaddress, sys; ipaddress.ip_address(sys.argv[1])' "$ha_ip" 2>/dev/null ||
    die "$ha_ip is not an IP address."

for name in cc-proxy cc-proxy-writer; do
    getent group "$name" >/dev/null || groupadd --system "$name"
    id "$name" &>/dev/null ||
        useradd --system --gid "$name" --no-create-home --home-dir / --shell /usr/bin/nologin "$name"
done

install -d -m 755 "$lib" "$etc"
install -m 755 cc_proxy.py "$lib/cc_proxy.py"
for unit in cc-proxy.service cc-proxy-writer.service; do
    sed "s|@PYTHON@|$python|" "$unit" | install -m 644 /dev/stdin "/etc/systemd/system/$unit"
done
printf '#!/bin/sh\nexec %s -I %s/cc_proxy.py "$@"\n' "$python" "$lib" |
    install -m 755 /dev/stdin /usr/local/bin/ccproxyctl

if [[ ! -e $etc/config.toml ]]; then
    # The address this computer uses to reach Home Assistant.
    listen=$(ip -o route get "$ha_ip" | sed -n 's/.* src \([^ ]*\).*/\1/p')
    [[ -n $listen ]] || die "This computer has no route to $ha_ip."
    sed "s|@LISTEN@|$listen|" config.toml | install -m 644 /dev/stdin "$etc/config.toml"
fi

systemctl daemon-reload
if [[ -e $etc/read.token ]]; then
    systemctl restart cc-proxy.service
    systemctl try-restart cc-proxy-writer.service
    echo "Updated. Keys and settings were kept."
else
    /usr/local/bin/ccproxyctl setup --ip "$ha_ip"
fi
