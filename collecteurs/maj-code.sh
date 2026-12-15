#!/bin/bash
# Les mises à jour du code du portfolio (paquets npm, image Node) : publie leur
# état pour la fenêtre des mises à jour, et lance le déploiement du matin.
#
#   maj-code.sh                    relevé (cron, deux fois par heure)
#   maj-code.sh matin              déploiement du matin, puis relevé (7 h 30)
#   maj-code.sh deployer web api   déploiement demandé par la page, puis relevé
#   maj-code.sh mode web manuel    mode demandé par la page, puis relevé
#
# Le travail est fait par `infra/maj-dependances.py`, dans le dépôt du
# portfolio. Ce script tourne en root (cron, maj-watch.sh) mais le lance sous le
# compte Alex, à qui appartient le dépôt : root n'exécute jamais le code du dépôt.
#
# Sortie : celle de maj-dependances.py (0 succès, 1 échec, 2 refus, 3 occupé).
# Journal : sudo journalctl -t maj-dependances
set -uo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
WWW=/volume1/docker/homelab/www
SORTIE=$WWW/code.json
OUTIL=/volume1/docker/portfolio/infra/maj-dependances.py

# Environnement vidé : celui de root (HOME=/root) n'a rien à faire chez Alex.
alex() { runuser -u Alex -- env -i HOME=/home/Alex PATH="$PATH" LANG=C.UTF-8 python3 "$OUTIL" "$@"; }
journal() { systemd-cat -t maj-dependances; }

# Fichier temporaire puis `mv -T`, comme maj-watch.sh : la page ne lit jamais un
# JSON à moitié écrit, et un relevé raté laisse le précédent en place.
publier() {
  local t; t=$(mktemp "$WWW/.code.XXXXXX") || return 1
  if alex releve > "$t" 2> >(journal) && jq -e '.version == 1' "$t" > /dev/null; then
    chmod 644 "$t"; mv -fT "$t" "$SORTIE"
  else
    rm -f "$t"; echo "✗ relevé en échec, code.json inchangé" | journal; return 1
  fi
}

case "${1:-}" in
  "") publier; exit ;;
  matin | deployer | mode) ;;
  *) echo "usage : maj-code.sh [matin | deployer APPLI… | mode APPLI auto|manuel]" >&2; exit 2 ;;
esac
alex "$@" 2>&1 | journal
code=${PIPESTATUS[0]}
publier
exit "$code"
