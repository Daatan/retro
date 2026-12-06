#!/bin/sh
# certbot deploy hook for the GCE VM `oracul` (Daatan/platform#72): reload nginx after a renewal.
#
# The VM's certs come from `certbot certonly`, which has no installer, so nothing else reloads
# nginx when certbot.timer renews them. nginx keeps the old cert in memory and serves it until it
# expires. (The EC2 box's `certbot --nginx` installer did the reload itself.)
#
# certbot runs every executable in /etc/letsencrypt/renewal-hooks/deploy/ once for each cert it
# actually renewed: never on a run that renewed nothing, and on `renew --dry-run` only with
# --run-deploy-hooks. `infra/gce_cutover.sh certs` installs this file there.
#
# A failed config test leaves nginx on its running config and the old cert. The hook then exits
# non-zero, which certbot logs; daatan's cert-expiry.yml still pages at fewer than 14 days.
set -e

if ! systemctl is-active --quiet nginx; then
  echo "certbot-reload-nginx: nginx is not running; nothing to reload"
  exit 0
fi
nginx -t -q
systemctl reload nginx
echo "certbot-reload-nginx: reloaded nginx for ${RENEWED_LINEAGE:-a renewed cert}"
