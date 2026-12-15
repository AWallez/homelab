#!/bin/bash
# Exécute ce que la page demande : mettre à jour des conteneurs, changer leur
# mode, ou relever les versions disponibles. Depuis le 15/12/2026, aussi le
# code du portfolio : le déployer, ou changer son mode, application par
# application (voir maj-code.sh).
#
# La page dépose `data/trigger.json` (seul fichier inscriptible, en PUT) ; ce
# script, lancé chaque minute par le cron root, le lit toutes les 5 s et passe
# la main à compose-auto-update.
#
# ⚠️ DEPUIS LE 25/09/2026, PLUS DE LISTE FIGÉE ICI. Elle obligeait à tenir deux
# listes à jour, et un nouveau conteneur n'était pas actionnable depuis la page.
# C'est compose-auto-update qui refuse un nom qu'il ne connaît pas. On garde
# seulement un contrôle de forme sur les noms : le fichier vient d'une page web.
set -uo pipefail
D=/volume1/docker/homelab/www/data
TRIG=$D/trigger.json; ST=$D/maj-status.json; LOCK=/var/lock/maj-watch.lock
OUTIL=/volume1/docker/tools/compose-auto-update
MAJ=/volume1/docker/homelab/www/maj.json   # export de compose-auto-update, relu après un relevé
CODE=/volume1/docker/homelab/maj-code.sh   # le code du portfolio

cau() { (cd "$OUTIL" && python3 -m compose_auto_update --config "$OUTIL/config.toml" "$@"); }

# ⚠️ jq et non printf : un message contenant un guillemet produisait un JSON
# invalide, et la page restait bloquée sur « en attente du démarrage ».
# ⚠️ Fichier temporaire puis `mv -T` (08/10/2026) : `data/` appartient à nginx
# et ce script tourne en root. Écrire directement dans `maj-status.json`
# suivrait un lien symbolique qui y aurait été posé, et le `chown` donnerait à
# nginx le fichier visé. `mv -T` remplace le lien sans le suivre.
st() {
  local t; t=$(mktemp "$D/.maj-status.XXXXXX") || return 0
  # Un `jq` en echec laissait un fichier vide, publie tel quel : la page lisait
  # un JSON invalide. L ancien etat reste alors en place.
  jq -nc --arg s "$1" --arg a "$(date '+%H:%M:%S')" --arg m "$2" --argjson ok "${3:-true}" \
     '{state:$s, at:$a, msg:$m, ok:$ok}' > "$t" || { rm -f "$t"; return 0; }
  chown 101:101 "$t" 2>/dev/null; chmod 664 "$t"; mv -fT "$t" "$ST"
}

nom_valide() { [[ "$1" =~ ^[a-z0-9][a-z0-9_.-]{0,62}$ ]]; }

# Les noms que voit Alexis. Un nom inconnu passe tel quel : c'est
# maj-dependances.py qui le refuse.
appli() { case "$1" in web) echo "le site" ;; api) echo "l'API" ;; admin) echo "le CRM" ;; *) echo "$1" ;; esac; }

# Le journal de chaque action rejoint celui de la passe de nuit :
#   journalctl -t compose-auto-update
journaliser() { systemd-cat -t compose-auto-update; }

run() {
  [ -f "$TRIG" ] || return 0
  if [ $(( $(date +%s) - $(stat -c %Y "$TRIG") )) -gt 300 ]; then rm -f "$TRIG"; return 0; fi
  ACTION=$(jq -r '.action // "appliquer"' "$TRIG" 2>/dev/null)

  case "$ACTION" in
    mode)
      NOM=$(jq -r '.nom // ""' "$TRIG" 2>/dev/null); MODE=$(jq -r '.mode // ""' "$TRIG" 2>/dev/null)
      rm -f "$TRIG"
      case "$MODE" in auto|manuel|defaut) ;; *) st "done" "mode refusé : « $MODE »" false; return 0 ;; esac
      nom_valide "$NOM" || { st "done" "nom refusé" false; return 0; }
      st running "$NOM passe en $MODE"
      cau mode "$NOM" "$MODE" 2>&1 | journaliser
      case "${PIPESTATUS[0]}" in
        0) st "done" "$NOM passe en $MODE" ;;
        3) st "done" "une passe est en cours, réessaie dans quelques minutes" false ;;
        *) st "done" "$NOM : changement refusé (journalctl -t compose-auto-update)" false ;;
      esac ;;

    # Conteneurs (`items`) et, depuis le 15/12/2026, code du portfolio (`apps`)
    # cochés ensemble : les conteneurs d'abord, puis le code.
    appliquer)
      SEL=$(jq -r '.items[]?' "$TRIG" 2>/dev/null | tr -d '\r')
      SELA=$(jq -r '.apps[]?' "$TRIG" 2>/dev/null | tr -d '\r'); rm -f "$TRIG"
      LISTE=""; for c in $SEL; do nom_valide "$c" && LISTE="$LISTE $c"; done
      APPS=""; NOMS=""
      for a in $SELA; do nom_valide "$a" && { APPS="$APPS $a"; NOMS="${NOMS:+$NOMS, }$(appli "$a")"; }; done
      [ -z "$LISTE$APPS" ] && { st "done" "aucun conteneur reconnu" false; return 0; }
      OK=0; RATES=""; FAIT=""
      for c in $LISTE; do
        st running "mise à jour de $c"
        cau appliquer "$c" 2>&1 | journaliser
        case "${PIPESTATUS[0]}" in
          0) OK=$((OK + 1)) ;;
          3) RATES="$RATES $c (passe en cours)" ;;
          *) RATES="$RATES $c" ;;
        esac
      done
      [ -n "$LISTE" ] && FAIT="$OK conteneur(s) mis à jour"
      # L'échec du code n'est pas affiché sur sa ligne : il est dit à part.
      RATEC=""
      if [ -n "$APPS" ]; then
        st running "déploiement en cours : $NOMS (quelques minutes)"
        # shellcheck disable=SC2086  # une application par mot
        "$CODE" deployer $APPS
        case $? in
          0) FAIT="${FAIT:+$FAIT, }en ligne : $NOMS" ;;
          3) RATEC="un déploiement était déjà en cours, $NOMS à relancer" ;;
          *) RATEC="déploiement en échec : $NOMS (sudo journalctl -t maj-dependances)" ;;
        esac
      fi
      if [ -z "$RATES$RATEC" ]; then st "done" "terminé : $FAIT"
      elif [ -z "$APPS" ]; then st "done" "terminé, en échec :$RATES ; la raison est affichée sur la ligne" false
      else
        M="terminé${FAIT:+ : $FAIT}"
        [ -n "$RATES" ] && M="$M ; en échec :$RATES, la raison est affichée sur la ligne"
        st "done" "$M${RATEC:+ ; $RATEC}" false
      fi ;;

    # Relevé à la demande (13/12/2026) : les versions disponibles, sans rien
    # installer. Le nombre trouvé est relu dans l'export que le relevé vient
    # d'écrire ; illisible, le message s'en passe plutôt que d'annoncer « rien ».
    releve)
      rm -f "$TRIG"
      st running "relevé des versions en cours"
      cau releve 2>&1 | journaliser
      R=${PIPESTATUS[0]}
      "$CODE"    # le code du portfolio aussi ; son échec est dans son journal
      case "$R" in
        0) N=$(jq -r '.dernier_releve.disponibles // ""' "$MAJ" 2>/dev/null)
           [[ "$N" =~ ^[0-9]+$ ]] || N=""
           case "$N" in
             "") st "done" "relevé terminé" ;;
             0) st "done" "relevé terminé : rien de nouveau" ;;
             1) st "done" "relevé terminé : 1 version disponible" ;;
             *) st "done" "relevé terminé : $N versions disponibles" ;;
           esac ;;
        3) st "done" "une passe est en cours, réessaie dans quelques minutes" false ;;
        *) st "done" "relevé en échec (journalctl -t compose-auto-update)" false ;;
      esac ;;

    # Le code du portfolio (15/12/2026). Une seule demande à la fois : un
    # déploiement prend plusieurs minutes, la page suit `maj-status.json`.
    code-deployer)
      SEL=$(jq -r '.apps[]?' "$TRIG" 2>/dev/null | tr -d '\r'); rm -f "$TRIG"
      LISTE=""; NOMS=""
      for a in $SEL; do nom_valide "$a" && { LISTE="$LISTE $a"; NOMS="${NOMS:+$NOMS, }$(appli "$a")"; }; done
      [ -z "$LISTE" ] && { st "done" "aucune application reconnue" false; return 0; }
      st running "déploiement en cours : $NOMS (quelques minutes)"
      # shellcheck disable=SC2086  # une application par mot
      "$CODE" deployer $LISTE
      case $? in
        0) st "done" "en ligne : $NOMS" ;;
        3) st "done" "un déploiement est déjà en cours, réessaie dans quelques minutes" false ;;
        *) st "done" "déploiement en échec (sudo journalctl -t maj-dependances)" false ;;
      esac ;;

    code-mode)
      APP=$(jq -r '.app // ""' "$TRIG" 2>/dev/null); MODE=$(jq -r '.mode // ""' "$TRIG" 2>/dev/null)
      rm -f "$TRIG"
      case "$MODE" in auto|manuel) ;; *) st "done" "mode refusé : « $MODE »" false; return 0 ;; esac
      nom_valide "$APP" || { st "done" "application refusée" false; return 0; }
      st running "$(appli "$APP") passe en $MODE"
      "$CODE" mode "$APP" "$MODE"
      case $? in
        0) st "done" "$(appli "$APP") passe en $MODE" ;;
        3) st "done" "un déploiement est en cours, réessaie dans quelques minutes" false ;;
        *) st "done" "changement refusé (sudo journalctl -t maj-dependances)" false ;;
      esac ;;

    *) rm -f "$TRIG"; st "done" "action inconnue" false ;;
  esac
}

exec 9>"$LOCK"; flock -n 9 || exit 0
for _ in $(seq 1 11); do run; sleep 5; done
