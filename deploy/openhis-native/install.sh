#!/bin/bash
# Install what the native OpenHIS stand-in needs on an Ubuntu 24.04 host without Docker. Run as root.
# Installs PostgreSQL 16, Java 17 and nginx without starting any system service or default cluster,
# generates the en_US.UTF-8 locale, creates the PostgreSQL account and the state folder.
# Packages live on the host's own disk: run this again after the host (or container) is rebuilt.
set -euo pipefail
PG_USER=${TH_NATIVE_PG_USER:-thpg}
STATE=${TH_NATIVE_STATE:-/srv/twinhospital-native/projects}
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }

# No default cluster and no service start during installation.
mkdir -p /etc/postgresql-common/createcluster.d
echo 'create_main_cluster = false' > /etc/postgresql-common/createcluster.d/00-no-main.conf
created_policy=
if [ ! -e /usr/sbin/policy-rc.d ]; then
  printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d; chmod 755 /usr/sbin/policy-rc.d; created_policy=1
fi
trap '[ -z "$created_policy" ] || rm -f /usr/sbin/policy-rc.d' EXIT
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends postgresql-16 postgresql-client-16 openjdk-17-jre-headless \
  nginx-light locales

# The seed database uses this collation.
grep -q '^en_US.UTF-8 UTF-8' /etc/locale.gen 2>/dev/null || echo 'en_US.UTF-8 UTF-8' >> /etc/locale.gen
locale-gen en_US.UTF-8 > /dev/null

getent passwd "$PG_USER" > /dev/null || useradd --system --no-create-home --shell /usr/sbin/nologin "$PG_USER"
mkdir -p "$STATE"; chmod 711 "$(dirname "$STATE")" "$STATE"
echo "ready: PostgreSQL $(/usr/lib/postgresql/16/bin/postgres --version | awk '{print $3}'), $(java -version 2>&1 | head -1), $(nginx -v 2>&1)"
