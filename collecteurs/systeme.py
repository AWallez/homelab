#!/usr/bin/env python3
"""Collecteur « systeme » du tableau de bord -> www/systeme.json.

    systeme.py            un passage (cron, chaque minute, en root)
    systeme.py --nuit     mesure seulement la place prise par chaque dossier (cron, la nuit)
    systeme.py --essai    affiche ce qui serait ecrit, n ecrit rien

Il alimente les cartes Memoire, Stockage, Securite, Acces, Reseau local et
Internet, les ventilateurs de la carte Temperatures et le detail de la carte
Sauvegarde. La page fusionne ce fichier avec `data.json`.

POURQUOI UN FICHIER A PART et non des blocs de plus dans `collect.sh` : chaque
script ecrit son propre fichier, aucune ecriture n est concurrente, et une
panne ici laisse le reste du tableau de bord intact.

POURQUOI PYTHON : une dizaine de formats a lire (cgroups, zram, /proc,
reponses JSON de la box et de nftables, journaux). En shell, chacun aurait
demande son `awk`. Bibliotheque standard seulement.

⚠️ AUCUN SECRET n est lu ni ecrit : ni contenu de fichier, ni jeton. Le controle
des droits teste si un compte SANS DROIT peut lire un fichier, sans l ouvrir.

Reglages propres a l installation : `systeme.conf`, a cote du script (voir
`systeme.conf.exemple`).
"""
import calendar
import configparser
import datetime
import fcntl
import glob
import ipaddress
import json
import mmap
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.request

# ⚠️ CRON NE FOURNIT QU UN PATH MINIMAL, sans /usr/sbin ou vivent `nft`,
# `dmidecode` et `runuser` : lance a la main tout marchait, par cron le pare-feu
# devenait « illisible » (05/10/2026, meme piege que `smart.sh` en aout).
os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

ICI = os.path.dirname(os.path.abspath(__file__))
SORTIE = os.path.join(ICI, "www", "systeme.json")
ETAT_DIR = "/var/lib/homelab-systeme"
ETAT = os.path.join(ETAT_DIR, "etat.json")
NUIT = os.path.join(ETAT_DIR, "espace.json")
SAUVEGARDE = "/var/lib/nas-backup.json"
MO = 1048576

ESSAI = "--essai" in sys.argv
NUIT_DEMANDEE = "--nuit" in sys.argv
MAINTENANT = time.time()
PROBLEMES = []          # ce qui n a pas pu etre lu, rendu dans le fichier


def note(msg):
    PROBLEMES.append(msg)


# ---------------------------------------------------------------- outils
def lire(chemin, defaut=""):
    try:
        with open(chemin, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return defaut


def entier(chemin, defaut=0):
    try:
        return int(lire(chemin).split()[0])
    except (ValueError, IndexError):
        return defaut


def cmd(args, delai=10):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=delai)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def mo(octets):
    return round(octets / MO)


def conf():
    c = configparser.ConfigParser(delimiters=("=",))
    c.optionxform = str                          # les noms de dossier gardent leur casse
    c.read(os.path.join(ICI, "systeme.conf"), encoding="utf-8")
    return c


CONF = conf()


def liste(section, cle):
    return [x.strip() for x in CONF.get(section, cle, fallback="").split(",") if x.strip()]


def charger_etat():
    try:
        return json.loads(lire(ETAT) or "{}")
    except ValueError:
        return {}


# ---------------------------------------------------------------- noms
def noms_adresses():
    """Adresse -> nom : celles de `systeme.conf`, puis les clients WireGuard,
    lus dans la configuration de wg-easy (commentaire « # Client: nom » suivi
    de sa ligne AllowedIPs). Une adresse inconnue reste affichee telle quelle."""
    n = dict(CONF.items("noms")) if CONF.has_section("noms") else {}
    conteneur = CONF.get("reseau", "wireguard", fallback="")
    if conteneur:
        nom = None
        for l in cmd(["docker", "exec", conteneur, "sh", "-c",
                      "grep -E '^# Client:|^AllowedIPs' /etc/wireguard/wg0.conf"]).splitlines():
            m = re.match(r"# Client:\s*(\S+)", l)
            if m:
                nom = m.group(1)
                continue
            m = re.match(r"AllowedIPs\s*=\s*([0-9.]+)/32", l)
            if m and nom:
                n.setdefault(m.group(1), nom)
                nom = None
    return n


def reseaux_locaux():
    return [ipaddress.ip_network(x) for x in
            liste("reseau", "locaux") or ["192.168.0.0/16", "10.0.0.0/8", "127.0.0.0/8"]]


LOCAUX = reseaux_locaux()


def local(ip):
    try:
        a = ipaddress.ip_address(ip.replace("::ffff:", ""))
    except ValueError:
        return True
    return any(a in r for r in LOCAUX)


# ---------------------------------------------------------------- memoire
def meminfo():
    m = {}
    for l in lire("/proc/meminfo").splitlines():
        k, _, v = l.partition(":")
        try:
            m[k] = int(v.split()[0]) * 1024
        except (ValueError, IndexError):
            pass
    return m


def zram():
    l = []
    for d in sorted(glob.glob("/sys/block/zram*")):
        s = lire(d + "/mm_stat").split()
        if len(s) < 3:
            continue
        algo = re.search(r"\[([^\]]+)\]", lire(d + "/comp_algorithm"))
        l.append({"n": os.path.basename(d), "algo": algo.group(1) if algo else "",
                  "orig": mo(int(s[0])), "compr": mo(int(s[1])), "used": mo(int(s[2])),
                  "cap": mo(entier(d + "/disksize"))})
    return l


def swaps():
    """Les espaces d echange HORS zram : la partition et le fichier, sur SSD."""
    l = []
    for ligne in lire("/proc/swaps").splitlines()[1:]:
        p = ligne.split()
        if len(p) < 4 or "zram" in p[0]:
            continue
        l.append({"n": "fichier" if p[1] == "file" else "ssd", "chemin": p[0],
                  "used": round(int(p[3]) / 1024), "size": round(int(p[2]) / 1024)})
    return l


def barrettes(etat):
    """Barrettes installees et emplacements libres (dmidecode, root). Recalcule
    toutes les six heures : une barrette ne s ajoute pas a chaud."""
    c = etat.get("ram")
    if c and MAINTENANT - c.get("t", 0) < 21600:
        return c["v"]
    sortie = cmd(["dmidecode", "-t", "17"])
    if not sortie:
        note("barrettes : dmidecode illisible (root ?)")
        return c["v"] if c else None
    tailles = re.findall(r"^\s*Size:\s*(.+)$", sortie, re.M)
    go = 0
    libres = 0
    for t in tailles:
        m = re.match(r"(\d+)\s*(GB|MB)", t)
        if m:
            go += int(m.group(1)) / (1024 if m.group(2) == "MB" else 1)
        else:
            libres += 1
    v = {"go": round(go), "slots": len(tailles), "libres": libres}
    etat["ram"] = {"t": MAINTENANT, "v": v}
    return v


CATEGORIES = [
    ("conteneurs", re.compile(r"docker-[0-9a-f]{12,}\.scope$")),
    ("docker", re.compile(r"/(containerd|docker|docker_serv)\.service$")),
    ("cameras", re.compile(r"camera|stream_serv|camerams")),
    ("photos", re.compile(r"photo|album|aiconsole|hetero|ai_serv|_ai_")),
]


def categorie(chemin):
    for k, rx in CATEGORIES:
        if rx.search(chemin):
            return k
    if chemin.startswith("system.slice/") and chemin.endswith(".service"):
        return "systeme"
    return "autres"


def nom_feuille(chemin, k, conteneurs):
    b = os.path.basename(chemin)
    if k == "conteneurs":
        m = re.search(r"docker-([0-9a-f]{12,})\.scope", b)
        return conteneurs.get(m.group(1)[:12], m.group(1)[:12]) if m else b
    if k == "autres":
        haut = chemin.split("/")[0]
        return {"user.slice": "sessions", "init.scope": "init"}.get(haut, haut.replace(".slice", ""))
    return re.sub(r"\.(service|scope)$", "", b).replace("@", " · ")


def cgroups(etat):
    """La memoire de CHAQUE groupe de processus, sans le cache : `anon` du cgroup
    et ce qui a ete evacue en swap. Les feuilles additionnees retombent sur le
    total du systeme a moins de 1 % (mesure le 05/10/2026). Le processeur se
    calcule entre deux passages, d apres `cpu.stat`."""
    racine = "/sys/fs/cgroup"
    conteneurs = {}
    for l in cmd(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"]).splitlines():
        i, _, n = l.partition(" ")
        conteneurs[i[:12]] = n
    prec = etat.get("cpu", {})
    dt = MAINTENANT - prec.get("t", 0)
    neuf = {"t": MAINTENANT}
    feuilles = []
    ooms = {}
    for d, sous, fichiers in os.walk(racine):
        if "memory.stat" not in fichiers:
            continue
        if any(os.path.exists(os.path.join(d, s, "memory.stat")) for s in sous):
            continue
        rel = os.path.relpath(d, racine)
        # Processus tues faute de memoire dans ce groupe, depuis sa creation.
        for l in lire(d + "/memory.events").splitlines():
            if l.startswith("oom_kill "):
                if int(l.split()[1]):
                    ooms[rel] = int(l.split()[1])
                break
        anon = 0
        for l in lire(d + "/memory.stat").splitlines():
            if l.startswith("anon "):
                anon = int(l.split()[1])
                break
        sw = entier(d + "/memory.swap.current")
        us = 0
        for l in lire(d + "/cpu.stat").splitlines():
            if l.startswith("usage_usec "):
                us = int(l.split()[1])
                break
        neuf[rel] = us
        cpu = None
        if rel in prec and 0 < dt < 600 and us >= prec[rel]:
            cpu = round((us - prec[rel]) / (dt * 1e6) * 100, 1)
        if anon or sw:
            feuilles.append((rel, anon, sw, cpu))
    etat["cpu"] = neuf
    # ⚠️ QUI A ETE TUE FAUTE DE MEMOIRE (09/10/2026). Le compteur de chaque groupe
    # ne fait que monter : une hausse entre deux passages est un processus tue
    # dans la minute, et le groupe dit lequel. Seuls les compteurs non nuls sont
    # gardes : un groupe absent vaut zero s il existait deja au passage precedent
    # (`prec`, qui les liste tous). Un groupe neuf avec un compteur deja positif
    # n est pas date : il est ignore.
    avant = etat.get("oomk", {})
    ev = [e for e in etat.get("oom_ev", []) if MAINTENANT - e[0] < 7 * 86400]
    for rel, v in ooms.items():
        if rel in prec and v > avant.get(rel, 0):
            ev.append([int(MAINTENANT), nom_feuille(rel, categorie(rel), conteneurs), v - avant.get(rel, 0)])
    etat["oomk"], etat["oom_ev"] = ooms, ev
    groupes = {}
    for rel, anon, sw, cpu in feuilles:
        k = categorie(rel)
        g = groupes.setdefault(k, {"k": k, "mo": 0, "t": 0, "l": {}})
        n = nom_feuille(rel, k, conteneurs)
        e = g["l"].setdefault(n, {"n": n, "mo": 0, "t": 0, "cpu": None})
        e["mo"] += anon
        e["t"] += sw
        if cpu is not None:
            e["cpu"] = round((e["cpu"] or 0) + cpu, 1)
    anon_conteneurs = {}
    for g in groupes.values():
        if g["k"] == "conteneurs":
            anon_conteneurs = {n: mo(e["mo"]) for n, e in g["l"].items()}
        l = sorted(g["l"].values(), key=lambda e: -(e["mo"] + e["t"]))
        for e in l:
            e["mo"], e["t"] = mo(e["mo"]), mo(e["t"])
        g["mo"] = sum(e["mo"] for e in l)
        g["t"] = sum(e["t"] for e in l)
        if g["k"] == "conteneurs":
            g["n"] = len(l)
            g["l"] = []                  # la page detaille les conteneurs par pile
            continue
        # Les tout petits processus sont regroupes : 60 lignes de 0 Mo noieraient
        # les 10 qui comptent. Leur somme reste exacte.
        gros = [e for e in l if e["mo"] + e["t"] >= 5]
        petits = [e for e in l if e["mo"] + e["t"] < 5]
        if len(petits) > 1:
            gros.append({"n": "%d autres" % len(petits), "mo": sum(e["mo"] for e in petits),
                         "t": sum(e["t"] for e in petits), "cpu": None})
        else:
            gros += petits
        g["l"] = [{k: v for k, v in e.items() if v is not None} for e in gros]
    # Pointe sur 24 h, par heure : une analyse ponctuelle reste visible une journee.
    pointes = etat.setdefault("pointes", {})
    h = int(MAINTENANT // 3600)
    for g in groupes.values():
        p = pointes.setdefault(g["k"], {})
        p[str(h)] = max(p.get(str(h), 0), g["mo"])
        for cle in [c for c in p if int(c) < h - 23]:
            del p[cle]
        g["p"] = max(p.values())
    return list(groupes.values()), anon_conteneurs


def pression():
    some = re.search(r"some avg10=([\d.]+) avg60=[\d.]+ avg300=([\d.]+)", lire("/proc/pressure/memory"))
    return (float(some.group(1)), float(some.group(2))) if some else (0.0, 0.0)


def oom_total():
    """Processus tues faute de memoire depuis le demarrage, tout le systeme."""
    m = re.search(r"^oom_kill (\d+)", lire("/proc/vmstat"), flags=re.M)
    return int(m.group(1)) if m else 0


def memoire(etat):
    m = meminfo()
    z = zram()
    sw = swaps()
    tot, libre = m.get("MemTotal", 0), m.get("MemFree", 0)
    prog = m.get("AnonPages", 0)
    cache = m.get("Cached", 0) + m.get("Buffers", 0)
    zr = sum(x["used"] for x in z) * MO
    noyau = max(0, tot - prog - zr - cache - libre)
    psi, psi5 = pression()
    g, anon = cgroups(etat)
    return {
        "tot": mo(tot), "dispo": mo(m.get("MemAvailable", 0)), "prog": mo(prog),
        "zram": mo(zr), "noyau": mo(noyau), "cache": mo(cache), "libre": mo(libre),
        "tasse": sum(x["orig"] for x in z), "zcap": sum(x["cap"] for x in z),
        "ssd": sum(x["used"] for x in sw), "psi": psi, "psi5": psi5,
        "ram": barrettes(etat), "g": g, "anon": anon,
        # Sur 24 h : le compte du noyau (tous les processus), et les noms releves
        # dans les groupes (voir `cgroups`).
        "oom": {"n24": ecart24(etat, "oom", oom_total()),
                "ev": [e for e in etat.get("oom_ev", []) if MAINTENANT - e[0] < 86400]},
        "det": {"zram": z, "swaps": [{k: v for k, v in x.items() if k != "chemin"} for x in sw],
                "noyau": {"slab_r": mo(m.get("SReclaimable", 0)), "slab_u": mo(m.get("SUnreclaim", 0)),
                          "pt": mo(m.get("PageTables", 0)), "ks": mo(m.get("KernelStack", 0))},
                "cache": {"actif": mo(m.get("Active(file)", 0)), "inactif": mo(m.get("Inactive(file)", 0)),
                          "shmem": mo(m.get("Shmem", 0))}},
    }


# ---------------------------------------------------------------- ventilateurs
NOMS_VENTILOS = {"cpufan": "processeur", "sysfan1": "boîtier 1", "sysfan2": "boîtier 2"}


def ventilateurs():
    """`/proc/it86/fan`, lisible en root seulement. Format UGOS :
    « sysfan1 speed:482 » ; repli sur les capteurs hwmon s il n existe pas.
    (Emplacement trouve dans le code de l application Stats Hub, 05/10/2026.)"""
    brut = lire("/proc/it86/fan")
    l = []
    for n, v in re.findall(r"(\S+)\s+speed[:\s]+(\d+)", brut):
        l.append({"n": NOMS_VENTILOS.get(n, n), "rpm": int(v)})
    if not l:
        for f in sorted(glob.glob("/sys/class/hwmon/hwmon*/fan*_input")):
            l.append({"n": os.path.basename(f).replace("_input", ""), "rpm": entier(f)})
    if not l:
        note("ventilateurs : /proc/it86/fan illisible (root ?)")
    return l


# ---------------------------------------------------------------- compteurs cumules
def ecart24(etat, cle, v):
    """Ce qu un compteur CUMULE a pris sur les dernieres 24 h (08/10/2026).
    Les coupures du lien comptent depuis le demarrage du NAS, les erreurs de la
    fibre depuis celui de la box : une seule coupure gardait la carte ambre
    jusqu au redemarrage suivant, des semaines plus tard. Un releve par heure
    est garde dans l etat ; un compteur qui recule (redemarrage) repart de zero."""
    h = etat.setdefault("cumul", {}).setdefault(cle, [])
    if h and v < h[-1][1]:
        h.clear()
    if not h or MAINTENANT - h[-1][0] >= 3600:
        h.append([int(MAINTENANT), v])
    while len(h) > 1 and MAINTENANT - h[1][0] >= 86400:
        h.pop(0)
    return max(0, v - h[0][1])


# ---------------------------------------------------------------- reseau local
def lien(etat):
    i = CONF.get("reseau", "interface", fallback="eth0")
    d = "/sys/class/net/" + i
    if not os.path.isdir(d):
        note("lien : interface %s introuvable" % i)
        return None
    cc = entier(d + "/carrier_changes")
    # Une montee au demarrage compte 1 ; chaque coupure ajoute une descente et
    # une remontee.
    coup = max(0, (cc - 1) // 2)
    return {"up": 1 if lire(d + "/operstate").strip() == "up" else 0,
            "vit": entier(d + "/speed"), "mtu": entier(d + "/mtu"),
            "coup": coup, "coup24": ecart24(etat, "lan.coup", coup),
            "err": entier(d + "/statistics/rx_errors")}


# ---------------------------------------------------------------- internet
def box(chemin):
    """Interface locale de la box : ces routes repondent SANS mot de passe.
    ⚠️ Le certificat est au nom de la box, pas de son adresse : on presente le
    bon nom (SNI) et on n exige pas la verification, sur le reseau local."""
    hote = CONF.get("box", "adresse", fallback="")
    nom = CONF.get("box", "nom", fallback="")
    if not hote:
        return None
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((hote, 443), timeout=4) as s:
            with ctx.wrap_socket(s, server_hostname=nom or hote) as t:
                t.sendall(("GET /api/v1/%s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n"
                           % (chemin, nom or hote)).encode())
                rep = b""
                while True:
                    b = t.recv(65536)
                    if not b:
                        break
                    rep += b
        tete, _, corps = rep.partition(b"\r\n\r\n")
        if b"chunked" in tete.lower():
            out, reste = b"", corps
            while reste:
                taille, _, reste = reste.partition(b"\r\n")
                n = int(taille.strip() or b"0", 16)
                if n == 0:
                    break
                out, reste = out + reste[:n], reste[n + 2:]
            corps = out
        return json.loads(corps.decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None


def latence():
    cible = CONF.get("box", "latence", fallback="1.1.1.1")
    t0 = time.monotonic()
    try:
        with socket.create_connection((cible, 443), timeout=3):
            return round((time.monotonic() - t0) * 1000)
    except OSError:
        return 0


def wan_minimal(etat, pourquoi):
    """La box ne repond pas, ou de travers (17/10/2026) : `wan` restait vide,
    la carte n avait plus rien a montrer et la coupure n etait jamais notee au
    journal (la bascule lit `wan.ok`). Un releve minimal a la place : Internet
    joint-il l exterieur (la sonde de la latence), et les debits deja releves.
    `muette` dit a la page que le reste (IPv6, abonnement, erreurs fibre,
    anciennete de la box) manque."""
    note("internet : " + pourquoi)
    h = etat.get("wan") or {}
    lat = latence()
    return {"ok": 1 if lat > 0 else 0, "muette": 1, "lat": lat, "boxup": -1,
            "h": h.get("h", []), "h7": h.get("h7", [])}


def internet(etat):
    ip, st, dev = box("wan/ip"), box("wan/ip/stats"), box("device")
    if not ip or not st:
        return wan_minimal(etat, "la box ne repond pas")
    # ⚠️ TOUTE LA LECTURE sous le meme filet : un champ absent plus bas
    # (`bytes`, un compteur non numerique) faisait tomber la section entiere.
    try:
        return internet_lu(etat, ip, st, dev)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return wan_minimal(etat, "reponse de la box inattendue")


def internet_lu(etat, ip, st, dev):
    w = ip[0]["wan"]
    s = st[0]["wan"]["ip"]["stats"]
    d = (dev or [{}])[0].get("device", {})
    # Adresses publiques de la maison, pour `securite_acces` : voir `maison()`.
    wip = w.get("ip", {})
    etat["maison"] = {"v4": wip.get("address", ""),
                      "v6": [p["prefix"] for p in wip.get("ip6prefix") or [] if p.get("prefix")]}
    rx, tx = int(s["rx"]["bytes"]), int(s["tx"]["bytes"])
    err = int(s["rx"].get("packetserrors", 0)) + int(s["tx"].get("packetserrors", 0))
    # Debit entre deux passages, puis moyenne par creneau de 10 min sur 24 h,
    # et par heure sur 7 jours (`h7`, bouton « 7 j » de la carte, 09/10/2026).
    # ⚠️ Les compteurs de la box ne bougent pas a chaque seconde : un debit
    # instantane vaudrait souvent 0, la moyenne du creneau lisse ces paliers.
    h = etat.setdefault("wan", {"prec": None, "creneau": None, "h": []})
    if "h7" not in h:
        # Premier passage : les heures closes se reconstruisent des creneaux de
        # 10 min deja releves, plutot que d attendre une semaine. L heure en
        # cours est laissee a l accumulateur, qui l ajoutera a sa cloture.
        par, now_h = {}, int(MAINTENANT // 3600) * 3600
        for t, r, e in h.get("h", []):
            if t // 3600 * 3600 < now_h:
                par.setdefault(t // 3600 * 3600, []).append((r, e))
        h["h7"] = [[t, round(sum(x[0] for x in v) / len(v)), round(sum(x[1] for x in v) / len(v))]
                   for t, v in sorted(par.items())]
    p = h.get("prec")
    if p and rx >= p[1] and tx >= p[2] and 0 < MAINTENANT - p[0] < 600:
        for cle, serie, pas, garde in (("creneau", "h", 600, 144), ("heure", "h7", 3600, 168)):
            c = int(MAINTENANT // pas) * pas
            cr = h.get(cle)
            if not cr or cr[0] != c:
                if cr and cr[3] > 0:
                    h.setdefault(serie, []).append([cr[0], round(cr[1] / cr[3]), round(cr[2] / cr[3])])
                cr = [c, 0, 0, 0]
            cr[1] += rx - p[1]
            cr[2] += tx - p[2]
            cr[3] += MAINTENANT - p[0]
            h[cle] = cr
            h[serie] = h.get(serie, [])[-garde:]
    h["prec"] = [MAINTENANT, rx, tx]
    return {
        "ok": 1 if w.get("ip", {}).get("state") == "Up" and w.get("link", {}).get("state") == "Up" else 0,
        "v6": 1 if w.get("ip", {}).get("ip6state") == "Up" else 0,
        "cd": s["rx"].get("contractualBandwidth", 0), "cu": s["tx"].get("contractualBandwidth", 0),
        "boxup": int(d.get("uptime", -1)), "err": err, "err24": ecart24(etat, "wan.err", err),
        "lat": latence(), "h": h["h"], "h7": h.get("h7", []),
    }


# ---------------------------------------------------------------- geolocalisation
class Mmdb:
    """Lecteur minimal du format MaxMind DB (`.mmdb`), en bibliotheque standard.
    Pourquoi pas le module `maxminddb` : ce script n a aucune dependance, et le
    format est simple, un arbre binaire sur les bits de l adresse puis une zone
    de donnees (https://maxmind.github.io/MaxMind-DB/).
    ⚠️ LE FICHIER EST PROJETE EN MEMOIRE (mmap), JAMAIS LU EN ENTIER : la base des
    villes pese 127 Mo, ce NAS n a pas de RAM disponible. Une recherche ne touche
    que quelques pages, que le noyau reprend quand il veut."""

    def __init__(self, chemin):
        with open(chemin, "rb") as f:
            self.m = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        meta = self.m.rfind(b"\xab\xcd\xefMaxMind.com")
        if meta < 0:
            raise ValueError("%s : pas une base mmdb" % chemin)
        meta += 14
        m = self._lit(meta, meta)[0]
        self.noeuds, self.taille = m["node_count"], m["record_size"]
        self.arbre = self.taille * 2 // 8 * self.noeuds
        self.base = self.arbre + 16          # seize octets nuls separent l arbre des donnees
        self.v6 = m["ip_version"] == 6
        # Dans une base IPv6, les adresses IPv4 sont rangees sous ::/96.
        n = 0
        if self.v6:
            for _ in range(96):
                if n >= self.noeuds:
                    break
                n = self._fils(n, 0)
        self.depart4 = n

    def _fils(self, n, bit):
        m, t = self.m, self.taille
        if t == 24:
            o = n * 6 + bit * 3
            return int.from_bytes(m[o:o + 3], "big")
        if t == 28:
            o = n * 7
            if bit:
                return ((m[o + 3] & 0x0F) << 24) | int.from_bytes(m[o + 4:o + 7], "big")
            return ((m[o + 3] & 0xF0) << 20) | int.from_bytes(m[o:o + 3], "big")
        o = n * 8 + bit * 4
        return int.from_bytes(m[o:o + 4], "big")

    def _lit(self, o, base):
        """Decode la valeur rangee a `o` ; rend (valeur, position suivante).
        `base` : origine des pointeurs (zone de donnees, ou metadonnees)."""
        m = self.m
        c = m[o]
        o += 1
        t = c >> 5
        if t == 1:                           # pointeur vers une valeur partagee
            ss, v = (c >> 3) & 3, c & 7
            k = ss + 1
            p = int.from_bytes(m[o:o + k], "big")
            p = (p if ss == 3 else (v << (8 * k)) | p) + (0, 2048, 526336, 0)[ss]
            return self._lit(base + p, base)[0], o + k
        if t == 0:                           # type etendu, dans l octet suivant
            t = 7 + m[o]
            o += 1
        n = c & 0x1F
        if n >= 29:
            k = n - 28
            n = (29, 285, 65821)[k - 1] + int.from_bytes(m[o:o + k], "big")
            o += k
        if t == 2:
            return m[o:o + n].decode("utf-8", "replace"), o + n
        if t == 7:
            d = {}
            for _ in range(n):
                cle, o = self._lit(o, base)
                d[cle], o = self._lit(o, base)
            return d, o
        if t == 11:
            l = []
            for _ in range(n):
                v, o = self._lit(o, base)
                l.append(v)
            return l, o
        if t == 3:
            return struct.unpack(">d", m[o:o + 8])[0], o + 8
        if t == 15:
            return struct.unpack(">f", m[o:o + 4])[0], o + 4
        if t == 14:
            return bool(n), o
        if t == 8:
            return int.from_bytes(m[o:o + n], "big", signed=n == 4), o + n
        if t in (5, 6, 9, 10):
            return int.from_bytes(m[o:o + n], "big"), o + n
        return bytes(m[o:o + n]), o + n

    def cherche(self, ip):
        a = ipaddress.ip_address(ip)
        if a.version == 6 and a.ipv4_mapped:
            a = a.ipv4_mapped
        if a.version == 6 and not self.v6:
            return None
        n, bits = (self.depart4, 32) if a.version == 4 else (0, 128)
        v = int(a)
        for i in range(bits - 1, -1, -1):
            if n >= self.noeuds:
                break
            n = self._fils(n, (v >> i) & 1)
        if n <= self.noeuds:                 # == noeuds : adresse absente de la base
            return None
        return self._lit(self.arbre + n - self.noeuds, self.base)[0]


GEO = {}
# Operateurs qui louent des serveurs ou vendent du VPN. Une connexion depuis
# l un d eux n est pas un telephone ni une box : elle merite un second regard.
# Simple indice, affiche comme tel, jamais une condition d alerte.
HEBERGEUR = re.compile(
    r"(?i)\b(m247|datacamp|cdn77|ovh|hetzner|digitalocean|amazon|google|microsoft|oracle|linode|"
    r"akamai|vultr|choopa|contabo|scaleway|leaseweb|clouvider|zenlayer|hostinger|ionos|proton|"
    r"mullvad|packethub|tefincom|private layer|torservers|tor exit|cloudflare|g-?core|worldstream|"
    r"nforce|ipxo|hosting|hoster|servers?|cloud|"
    r"data ?cent(er|re)|vpn)\b")

# Type de ligne d une connexion exterieure (06/12/2026) : box fixe ou donnees
# mobiles. L operateur seul ne le dit pas, Bouygues, Orange et SFR vendent les
# deux sous le meme nom. Indices, du plus sur au moins sur :
# 1. le nom inverse de l adresse, que chaque operateur donne a ses lignes.
#    Releves du 06/12 : Free mobile « coucou-networks.fr », box « subs.proxad.net » ;
#    Orange mobile « mobile.fr.orangecustomers.net », box « abo.wanadoo.fr » ;
#    Bouygues box « abo.bbox.fr » ; SFR box « rev.sfr.net ».
# 2. le nom de l operateur, quand il est propre au mobile (« Free Mobile »).
# 3. le registre public du bloc d adresses (RIPE) : « BOUYGTEL-ISP-WIRELINE »,
#    « Orange Mobile », « GPRS »… Necessaire pour Bouygues, dont les adresses
#    mobiles, et certaines fixes, n ont pas de nom inverse.
PTR_MOBILE = re.compile(r"(?i)(coucou-networks\.fr|\.mobile\.fr\.orangecustomers\.net"
                        r"|(^|[.-])(mobile|gprs|lte|[345]g)([.-]|$))")
PTR_FIXE = re.compile(r"(?i)(\.abo\.bbox\.fr|\.abo\.wanadoo\.fr|\.(subs|fbx)\.proxad\.net|\.rev\.sfr\.net"
                      r"|numericable|(^|[.-])(x?dsl|ftth|fttb|fib(re|er)|cable|broadband)([.-]|$))")
REG_MOBILE = re.compile(r"(?i)(mobile|gprs|\b[345]g\b|\blte\b|wireless)")
REG_FIXE = re.compile(r"(?i)(wireline|\bx?dsl\b|ftth|fttb|fibre|fiber|broadband|freebox|livebox|bbox"
                      r"|proxad|\bcable\b)")


def nom_inverse(ip):
    """Nom DNS inverse d une adresse, ou "". 4 s au plus : `gethostbyaddr` n a
    pas de delai, et un resolveur muet bloquerait tout le collecteur. 2 s ne
    suffisaient pas a un nom absent du cache du resolveur (mesure du 06/12)."""
    r = {}

    def cherche():
        try:
            r["n"] = socket.gethostbyaddr(ip)[0]
        except (OSError, UnicodeError):
            pass
    t = threading.Thread(target=cherche, daemon=True)
    t.start()
    t.join(4)
    return r.get("n", "")


def registre(ip):
    """Nom et remarques du bloc d adresses dans le registre public, ou "".
    ⚠️ SEULE REQUETE VERS L EXTERIEUR DE LA CARTE : le RDAP du RIPE (registre
    europeen, qui renvoie vers le bon registre ailleurs), une fois par adresse,
    garde 30 jours avec la localisation. 3 s au plus, sans compte ni cle."""
    req = urllib.request.Request("https://rdap.db.ripe.net/ip/" + ip,
                                 headers={"Accept": "application/rdap+json"})
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            d = json.load(r)
    except (OSError, ValueError):
        return ""
    return " ".join([d.get("name") or ""] + [" ".join(x.get("description") or [])
                                             for x in d.get("remarks") or []])


def type_ligne(ip, org, heb):
    """« fixe », « mobile », « heb » (hebergeur ou VPN) ou "" (inconnu). Simple
    indice, affiche comme tel, jamais une condition d alerte. Le registre n est
    interroge que si rien d autre n a tranche."""
    if heb:
        return "heb"
    ptr = nom_inverse(ip)
    if PTR_MOBILE.search(ptr):
        return "mobile"
    if PTR_FIXE.search(ptr):
        return "fixe"
    if re.search(r"(?i)\bmobile\b", org or ""):
        return "mobile"
    reg = registre(ip)
    if REG_MOBILE.search(reg):
        return "mobile"
    if REG_FIXE.search(reg):
        return "fixe"
    return ""


def bases_geo():
    """Les deux bases DB-IP Lite (villes, operateurs), ouvertes une fois par
    passage. Gratuites, licence CC BY 4.0, refaites chaque mois par
    `maj-geoip.sh`. Absentes : la carte se passe de localisation."""
    if "b" not in GEO:
        GEO["b"] = []
        for cle, defaut in (("ville", "dbip-city-lite.mmdb"), ("asn", "dbip-asn-lite.mmdb")):
            chemin = CONF.get("geoip", cle, fallback=os.path.join(ICI, "geoip", defaut))
            try:
                GEO["b"].append(Mmdb(chemin))
            except (OSError, ValueError, KeyError) as e:
                note("geolocalisation : %s" % e)
                GEO["b"].append(None)
    return GEO["b"]


def nom_fr(x):
    n = (x or {}).get("names") or {}
    return n.get("fr") or n.get("en") or ""


def localiser(ip, etat):
    """Adresse publique -> [code pays, pays, ville, operateur, hebergeur 0/1,
    type de ligne] (voir `type_ligne`).
    Gardee 30 jours dans l etat : une adresse revient souvent (meme telephone,
    meme attaquant), et la base ne change qu une fois par mois.
    ⚠️ La ville d une adresse MOBILE est souvent celle du coeur de reseau de
    l operateur, pas celle du telephone : le pays et l operateur sont fiables,
    la ville est un indice. Meme chose pour les box Bouygues, reparties dans
    toute la France a partir de grands blocs nationaux.
    ⚠️ Une entree d avant le 06/12/2026 n a que cinq valeurs : refaite, sinon
    la carte attendrait un mois avant d afficher le type de ligne."""
    cache = etat.setdefault("geo", {})
    c = cache.get(ip)
    if c and MAINTENANT - c["t"] < 30 * 86400 and len(c["v"]) >= 6:
        return c["v"]
    ville, asn = bases_geo()
    if not ville and not asn:
        return None
    try:
        g = (ville.cherche(ip) if ville else None) or {}
        o = (asn.cherche(ip) if asn else None) or {}
    except (ValueError, IndexError, KeyError, TypeError, struct.error) as e:
        note("geolocalisation de %s : %s" % (ip, e))
        return None
    org = o.get("autonomous_system_organization", "")
    heb = int(bool(org and HEBERGEUR.search(org)))
    v = [(g.get("country") or {}).get("iso_code", ""), nom_fr(g.get("country")), nom_fr(g.get("city")),
         org, heb, type_ligne(ip, org, heb)]
    cache[ip] = {"t": int(MAINTENANT), "v": v}
    return v


def maison(etat):
    """Adresses publiques de la maison, relevees sur la box par `internet()`.
    ⚠️ UNE CONNEXION VENUE DE LA MAISON PEUT ARRIVER AVEC CETTE ADRESSE : l appli
    UGREEN qui passe par son relais (UGREENlink) depuis le Wi-Fi, ou un service
    publie appele depuis le reseau local. Comptee « depuis Internet », elle
    allumait Securite et Acces pour rien (08/10/2026)."""
    m = etat.get("maison") or {}
    v6 = []
    for p in m.get("v6") or []:
        try:
            v6.append(ipaddress.ip_network(p, strict=False))
        except ValueError:
            pass
    return m.get("v4") or "", v6


def de_la_maison(ip, v4, v6):
    try:
        a = ipaddress.ip_address(ip.replace("::ffff:", ""))
    except ValueError:
        return False
    return (v4 and str(a) == v4) or any(a in r for r in v6)


# ---------------------------------------------------------------- securite et acces
JOURNAL = re.compile(r"^(\S+)\s+\S+\s+sshd\[\d+\]:\s+(.*)$")
EVENEMENTS = [
    (re.compile(r"Accepted (publickey|password) for (\S+) from ([0-9a-fA-F.:]+)"), True),
    (re.compile(r"Failed (?:password|publickey) for (?:invalid user )?(\S+) from ([0-9a-fA-F.:]+)"), False),
    (re.compile(r"Invalid user (\S+) from ([0-9a-fA-F.:]+)"), False),
]


VUS_INODES = set()


def lignes_nouvelles(etat, chemin, depart_max=0):
    """Lignes AJOUTEES a un journal depuis le passage precedent (08/10/2026).
    Les journaux etaient relus EN ENTIER chaque minute, archives comprises :
    31,7 Mo passes aux expressions regulieres, et un pic de 93 Mo de memoire
    sur un NAS qui n en a pas. Sans compter que la supervision fabrique elle-meme
    les trois quarts d `auth.log` (sessions de ses taches cron).
    ⚠️ LA POSITION EST RETENUE PAR INODE, pas par nom : quand `auth.log` est
    archive en `auth.log.1`, il garde son inode, et la lecture reprend la ou
    elle en etait, sans relire ni compter deux fois. Le nouveau `auth.log` est un
    nouvel inode, lu depuis le debut. Un fichier tronque sur place repart aussi
    du debut. Une archive non modifiee depuis 24 h n est meme pas ouverte.
    `depart_max` : un fichier jamais lu n est pris que sur ses derniers octets.
    Le journal web d UGOS pese 35 Mo ; le lire en entier au premier passage
    aurait refait le pic de memoire ci-dessus."""
    try:
        st = os.stat(chemin)
    except OSError:
        return []
    if st.st_mtime < MAINTENANT - 86400:
        return []
    cle = str(st.st_ino)
    pos = etat.setdefault("journaux", {})
    debut = pos.get(cle, max(0, st.st_size - depart_max) if depart_max else 0)
    if debut > st.st_size:
        debut = 0
    try:
        with open(chemin, "rb") as f:
            f.seek(debut)
            data = f.read()
    except OSError:
        return []
    # Parti au milieu d une ligne (premier passage avec `depart_max`) : on la saute.
    saut = 0
    if cle not in pos and debut:
        saut = data.find(b"\n") + 1
    # Une ligne en cours d ecriture, sans fin de ligne, attendra le passage suivant.
    fin = data.rfind(b"\n") + 1
    pos[cle] = debut + fin
    VUS_INODES.add(cle)
    return data[saut:fin].decode("utf-8", "replace").splitlines() if fin > saut else []


def evenements(etat, cle, nouveaux):
    """Ajoute les connexions lues a celles deja gardees dans l etat, et oublie ce
    qui a plus de 24 h. Bornees aux 5 000 plus recentes : une force brute ne doit
    pas faire gonfler l etat. Rend des COPIES, que l appelant peut modifier."""
    debut = MAINTENANT - 86400
    l = [e for e in etat.get(cle, []) if e["t"] >= debut] + [e for e in nouveaux if e["t"] >= debut]
    etat[cle] = l[-5000:]
    return [dict(e) for e in etat[cle]]


def journal_ssh(etat):
    """Connexions SSH des dernieres 24 h, lues dans `auth.log` (et l archive de
    la veille). Horodatage ISO, comme UGOS l ecrit."""
    debut = MAINTENANT - 86400
    ev = []
    for f in ("/var/log/auth.log.1", "/var/log/auth.log"):
        for l in lignes_nouvelles(etat, f):
            m = JOURNAL.match(l)
            if not m:
                continue
            try:
                t = time.mktime(time.strptime(m.group(1)[:19], "%Y-%m-%dT%H:%M:%S"))
            except ValueError:
                continue
            if t < debut:
                continue
            for rx, ok in EVENEMENTS:
                e = rx.search(m.group(2))
                if not e:
                    continue
                if ok:
                    ev.append({"t": int(t), "s": "SSH", "u": e.group(2), "ip": e.group(3), "ok": True,
                               "r": "clé" if e.group(1) == "publickey" else "mot de passe"})
                else:
                    ev.append({"t": int(t), "s": "SSH", "u": e.group(1), "ip": e.group(2), "ok": False,
                               "r": "refusée"})
                break
    return evenements(etat, "ev_ssh", ev)


UGOS = re.compile(r"\s(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\.\d+\s+\S+\s+insertLog login User \[([^\]]*)\]"
                  r" from \[([^\]]*)\]\s*(.*)$")


def journal_ugos(etat):
    """Connexions a l interface UGOS des dernieres 24 h, lues dans le journal
    de `log_serv` (root seulement). Forme reperee le 05/10/2026 :
    « insertLog login User [admin] from [192.168.1.10] logged in successfully. »,
    suivie de « using biometrics » depuis l application mobile.
    ⚠️ AUCUN ECHEC N AVAIT ENCORE ETE JOURNALISE : on ne connait pas leur
    formulation. Toute ligne de connexion qui ne dit pas « successfully » est
    donc comptee comme refusee, plutot que de passer inapercue. Heure locale."""
    debut = MAINTENANT - 86400
    ev = []
    for f in ("/var/ugreen/log/log_serv.slog.1", "/var/ugreen/log/log_serv.slog"):
        for l in lignes_nouvelles(etat, f):
            m = UGOS.search(l)
            if not m:
                continue
            try:
                t = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                continue
            if t < debut:
                continue
            ok = "successfully" in m.group(4)
            ev.append({"t": int(t), "s": "UGOS", "u": m.group(2), "ip": m.group(3), "ok": ok,
                       "r": ("biométrie" if "biometric" in m.group(4) else "mot de passe") if ok else "refusée"})
    return evenements(etat, "ev_ugos", ev)


# ---------------------------------------------- appareil et duree des sessions
# Le journal web d UGOS (nginx, 06/12/2026) : chaque requete avec son adresse,
# son heure et la signature du client. On y lit, pour chaque connexion UGOS
# reussie, l appareil (signature de la requete de connexion, sinon la plus
# frequente) et la duree : de la connexion a la derniere requete de la meme
# adresse. L appli envoie un « heartbeat » regulier tant qu elle est ouverte.
NGINX = re.compile(r'^(\S+) \S+ \S+ \[(\d\d)/(\w{3})/(\d{4}):(\d\d):(\d\d):(\d\d) ([+-])(\d\d)(\d\d)\] '
                   r'"\S+ (\S+)[^"]*"(?: http_version="[^"]*")? \d{3} \d+ "[^"]*" "([^"]*)"')
MOIS = {m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                                    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}
# Signatures qui ne designent pas l appareil : le lecteur video des cameras,
# les bibliotheques internes de l appli, les outils.
TECHNIQUES = re.compile(r"(?i)^(ZLMediaKit|Go-http-client|okhttp|curl|python|wget|Dart)")
# Plus de 30 min sans requete : la session etait finie, la suite est une autre.
TROU_SESSION = 1800


def heure_nginx(m):
    """Horodatage d une ligne nginx. Les mois sont lus a la main : `strptime`
    depend de la langue du systeme, que cron ne fixe pas."""
    dt = datetime.datetime(int(m.group(4)), MOIS.get(m.group(3), 1), int(m.group(2)),
                           int(m.group(5)), int(m.group(6)), int(m.group(7)))
    decalage = (int(m.group(9)) * 3600 + int(m.group(10)) * 60) * (1 if m.group(8) == "+" else -1)
    return calendar.timegm(dt.timetuple()) - decalage


def appareil(ua):
    """Signature du client (User-Agent) -> « appli UGREEN · Android »,
    « navigateur Firefox · Windows »… ou "" si elle ne dit rien d utile.
    Signatures relevees le 06/12/2026 : « Ug/Android », « UGNASPRO/… iOS … »
    (appli iPhone), client de bureau Electron (« ???/1.21.0 … Electron/… »)."""
    if not ua or TECHNIQUES.match(ua):
        return ""
    systeme_ = ("iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else "Android" if "Android" in ua
                else "Windows" if "Windows" in ua else "macOS" if "Mac OS X" in ua or "Macintosh" in ua
                else "Linux" if "Linux" in ua else "")
    if ua.startswith("Ug/Android"):
        return "appli UGREEN · Android"
    if ua.startswith("UGNASPRO"):
        return "appli UGREEN · iPhone ou iPad"
    if "Electron/" in ua:
        return "appli UGREEN de bureau" + (" · " + systeme_ if systeme_ else "")
    nav = ("Edge" if "Edg/" in ua else "Firefox" if "Firefox/" in ua else "Chrome" if "Chrome/" in ua
           else "Safari" if "Safari/" in ua else "")
    if nav:
        return "navigateur " + nav + (" · " + systeme_ if systeme_ else "")
    return ua.split("/")[0].split(" ")[0][:24]


def sessions_ugos(etat, ev):
    """[debut, derniere requete, signature de la connexion, {signature: nombre}]
    pour chaque connexion UGOS reussie des 24 h, cle « adresse|heure ».
    Gardees dans l etat : le journal n est lu qu une fois, ligne par ligne."""
    debut = MAINTENANT - 86400
    s = {k: v for k, v in (etat.get("ug_sessions") or {}).items() if v[0] >= debut}
    for e in ev:
        if e["s"] == "UGOS" and e["ok"]:
            s.setdefault("%s|%d" % (e["ip"], e["t"]), [e["t"], e["t"], "", {}])
    par_ip = {}
    for k, v in s.items():
        par_ip.setdefault(k.rsplit("|", 1)[0], []).append(v)
    for l in par_ip.values():
        l.sort(key=lambda v: v[0])
    for f in ("/var/log/nginx/access.log.1", "/var/log/nginx/access.log"):
        for l in lignes_nouvelles(etat, f, depart_max=4 << 20):
            m = NGINX.match(l)
            if not m or m.group(1) not in par_ip:
                continue
            t = heure_nginx(m)
            # la requete de connexion precede de peu la ligne du journal d UGOS
            cands = [v for v in par_ip[m.group(1)] if v[0] - 120 <= t]
            if not cands or t - cands[-1][1] > TROU_SESSION:
                continue
            v = cands[-1]
            v[1] = max(v[1], t)
            ua = m.group(12)
            if "/verify/login" in m.group(11) and abs(t - v[0]) <= 120:
                v[2] = ua
            elif not TECHNIQUES.match(ua) and (ua in v[3] or len(v[3]) < 5):
                v[3][ua] = v[3].get(ua, 0) + 1
    etat["ug_sessions"] = dict(sorted(s.items(), key=lambda kv: -kv[1][0])[:300])
    return s


def detail_session(v):
    """(appareil, duree en secondes, encore active 0/1) d une session."""
    ua = v[2] or (max(v[3], key=v[3].get) if v[3] else "")
    return appareil(ua), int(v[1] - v[0]), int(MAINTENANT - v[1] < 300)


def sessions(noms):
    """Connexions ouvertes maintenant, par protocole, avec le nom de la machine."""
    ports = {"3260": "iSCSI", "22": "SSH", "445": "SMB"}
    vus = {}
    for l in cmd(["ss", "-Htn", "state", "established"]).splitlines():
        p = l.split()
        if len(p) < 4:
            continue
        port = p[2].rsplit(":", 1)[-1]
        if port not in ports:
            continue
        ip = p[3].rsplit(":", 1)[0].strip("[]").replace("::ffff:", "")
        cle = (ports[port], noms.get(ip, ip))
        vus[cle] = vus.get(cle, 0) + 1
    out = []
    for proto in ("iSCSI", "SSH", "SMB"):
        l = [(n, c) for (p, n), c in vus.items() if p == proto]
        if not l:
            out.append({"t": proto, "n": "", "c": 0})
        for n, c in sorted(l, key=lambda x: -x[1]):
            out.append({"t": proto, "n": n, "c": c})
    return out


def regles_parefeu():
    """Regles du pare-feu des conteneurs. On verifie que CHAQUE reseau Docker
    prevu par `firewall-docker-rules.sh` a sa regle : un simple compte ne
    dirait pas lequel manque."""
    brut = cmd(["nft", "-j", "list", "chain", "ip", "filter", "DOCKER-USER"])
    if not brut:
        note("pare-feu : nft illisible (root ?)")
        return None, []
    try:
        regles = [x["rule"] for x in json.loads(brut)["nftables"] if "rule" in x]
    except (ValueError, KeyError):
        return None, []
    acceptees, interfaces = 0, set()
    for r in regles:
        e = r.get("expr", [])
        if any("jump" in x and x["jump"].get("target") == "UG_FORWARD" for x in e):
            break
        if any("accept" in x for x in e):
            acceptees += 1
        for x in e:
            m = x.get("match", {})
            if m.get("left", {}).get("meta", {}).get("key") in ("iifname", "oifname"):
                interfaces.add(m.get("right"))
    script = lire(CONF.get("securite", "script_parefeu", fallback="/usr/local/bin/firewall-docker-rules.sh"))
    prevus = re.findall(r'NET_\w+="([^"]+)"', script) + (["bridge"] if "docker0" in script else [])
    manq = []
    for n in prevus:
        i = cmd(["docker", "network", "inspect", "-f", "{{.Id}}", n]).strip()
        if not i:
            continue                      # reseau supprime : plus rien a ouvrir
        pont = "docker0" if n == "bridge" else "br-" + i[:12]
        if pont not in interfaces:
            manq.append(n)
    return acceptees, manq


def fichiers_ouverts(etat):
    """Fichiers sensibles lisibles par un compte SANS DROIT (`nobody`). On teste
    l acces, on n ouvre rien. ⚠️ `stat` ment sur ce volume (ACL UGOS) : seul un
    vrai test d acces dit la verite. Toutes les cinq minutes."""
    c = etat.get("ouverts")
    if c and MAINTENANT - c.get("t", 0) < 300:
        return c["v"], c["n"]
    base = CONF.get("securite", "racine", fallback="/volume1/docker")
    l = []
    for motif in liste("securite", "sensibles") or ["*/.env", "*/*.env", "*/*/.env"]:
        l += glob.glob(os.path.join(base, motif))
    l = sorted(set(f for f in l if os.path.isfile(f)))
    ouverts = []
    for f in l:
        try:
            r = subprocess.run(["runuser", "-u", "nobody", "--", "test", "-r", f],
                               capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            note("fichiers sensibles : runuser indisponible")
            return [], 0
        if r.returncode == 0:
            ouverts.append(os.path.relpath(f, base))
    etat["ouverts"] = {"t": MAINTENANT, "v": ouverts, "n": len(l)}
    return ouverts, len(l)


def securite_acces(etat):
    noms = noms_adresses()
    ev = journal_ssh(etat) + journal_ugos(etat)
    # ⚠️ AVANT le menage des positions ci-dessous : le journal web d UGOS doit
    # etre compte parmi les fichiers vus, sinon sa position serait oubliee et
    # relue a chaque passage.
    sess = sessions_ugos(etat, ev)
    # Les positions des fichiers disparus (archives purgees) sont oubliees.
    etat["journaux"] = {k: v for k, v in (etat.get("journaux") or {}).items() if k in VUS_INODES}
    # L adresse devient un nom quand on la connait ; une adresse inconnue reste
    # affichee telle quelle, c est justement elle qu il faut remarquer.
    # Celle de la box est la maison, pas Internet (voir `maison()`).
    v4, v6 = maison(etat)
    vpn = ipaddress.ip_network(CONF.get("reseau", "vpn", fallback="10.8.0.0/24"))
    ext = 0
    geo = {}
    for e in ev:
        ip = e.pop("ip")
        # Appareil et duree, pour TOUTES les connexions UGOS reussies, reseau
        # local compris (demande du 06/12/2026) : on veut tout voir.
        v = sess.get("%s|%d" % (ip, e["t"])) if e["s"] == "UGOS" and e["ok"] else None
        if v:
            e["a"], e["d"], e["v"] = detail_session(v)
        chez_soi = de_la_maison(ip, v4, v6)
        e["x"] = not chez_soi and not local(ip)
        ext += e["x"]
        e["n"] = noms.get(ip, "maison (IP publique)" if chez_soi else ip)
        # D ou vient une connexion qui n est pas d Internet : le type de ligne
        # des connexions exterieures est, lui, dans `geo` (voir `type_ligne`).
        if not e["x"]:
            try:
                e["k"] = "vpn" if ipaddress.ip_address(ip.replace("::ffff:", "")) in vpn else "lan"
            except ValueError:
                e["k"] = "lan"
            if chez_soi:
                e["k"] = "maison"
        # D ou vient une connexion exterieure : pays, ville, operateur. C est ce
        # qui dit si elle est inquietante (un telephone en 5G en France, ou un
        # hebergeur a l autre bout du monde). Cle : le nom affiche.
        if e["x"] and e["n"] not in geo:
            g = localiser(ip, etat)
            if g:
                geo[e["n"]] = g
    cache = etat.get("geo") or {}
    if len(cache) > 400:                  # une force brute ne doit pas faire gonfler l etat
        etat["geo"] = dict(sorted(cache.items(), key=lambda kv: -kv[1]["t"])[:400])
    refus = sum(1 for e in ev if not e["ok"])
    fw, manq = regles_parefeu()
    ouverts, verifies = fichiers_ouverts(etat) if os.geteuid() == 0 else (None, 0)
    if ouverts is None:
        note("fichiers sensibles : controle reserve a root")
    ssh = bool(cmd(["ss", "-Hltn", "sport", "=", ":22"]).strip())
    secu = {"fw": fw, "manq": manq, "ouverts": ouverts or [], "verifies": verifies,
            "refus": refus, "ext": ext, "ssh": ssh}
    # Les connexions identiques qui se suivent sont regroupees ICI, sur les 24 h
    # entieres : regroupees par la page sur les seules huit dernieres, un
    # script qui se connecte en boucle affichait « x8 » au lieu de « x117 ».
    groupes = []
    for e in sorted(ev, key=lambda e: -e["t"]):
        p = groupes[-1] if groupes else None
        if p and all(p[k] == e[k] for k in ("s", "u", "n", "r", "ok")):
            p["c"] += 1
        else:
            groupes.append(dict(e, c=1))
    # TOUTES les connexions des 24 h, pour la fenetre de la carte (05/10/2026),
    # en tableaux courts : [heure, service, compte, machine, methode, ok, Internet,
    # appareil, duree en s (-1 : inconnue), encore active, reseau « lan », « vpn »
    # ou « maison » (vide si Internet : voir `geo`)]. Les quatre derniers depuis
    # le 06/12/2026. Bornees aux 600 plus recentes : une attaque en force brute
    # ne doit pas faire gonfler un fichier que la page relit toutes les 20 s. `n`
    # garde le vrai total, la fenetre dit quand la liste est coupee.
    tous = [[e["t"], e["s"], e["u"], e["n"], e["r"], int(e["ok"]), int(e["x"]),
             e.get("a", ""), e.get("d", -1), e.get("v", 0), e.get("k", "")]
            for e in sorted(ev, key=lambda e: -e["t"])[:600]]
    acces = {"now": sessions(noms), "log": groupes[:8], "ev": tous, "n": len(ev), "ext": ext, "geo": geo}
    return secu, acces


# ---------------------------------------------------------------- stockage
def slots():
    """Slot -> controleur, d apres `nvme-slots.sh` (identite par numero de serie)."""
    s = {}
    for l in cmd([CONF.get("stockage", "slots", fallback=os.path.join(ICI, "nvme-slots.sh"))]).splitlines():
        p = l.split()
        if len(p) == 2:
            s[p[1]] = "nvme" + p[0]
    return s


def disque(dev):
    """« nvme1n1p2 » -> « nvme1 » : le controleur d une partition."""
    m = re.match(r"(nvme\d+)n\d+", os.path.basename(dev))
    return m.group(1) if m else None


def montage(point):
    for l in lire("/proc/mounts").splitlines():
        p = l.split()
        if len(p) > 2 and p[1] == point:
            return p[0], p[2]
    return None, None


def occupe(point):
    try:
        s = os.statvfs(point)
    except OSError:
        return 0, 0
    return s.f_blocks * s.f_frsize, (s.f_blocks - s.f_bfree) * s.f_frsize


def alloue(chemin):
    """Place reellement allouee sous un dossier, sous-volumes btrfs compris (a la
    difference de `du -x`). Pour les quelques gros fichiers des disques iSCSI."""
    t = 0
    for d, _, fichiers in os.walk(chemin):
        for f in fichiers:
            try:
                t += os.lstat(os.path.join(d, f)).st_blocks * 512
            except OSError:
                pass
    return t


def ntfs_occupation(chemin):
    """Ce que Windows occupe dans un disque iSCSI, lu dans le fichier qui le porte.

    ⚠️ LECTURE SEULE, ET SEULEMENT DES STRUCTURES DE NTFS (09/10/2026) : la table
    des partitions (GPT, sinon MBR), le secteur de demarrage NTFS, puis deux
    enregistrements de la MFT : $Volume pour le nom du volume, $Bitmap pour la
    carte des amas occupes, dont on compte les bits a 1. Aucun fichier de
    l utilisateur n est lu. Le resultat suit Windows a quelques secondes pres :
    NTFS n ecrit sa carte sur le disque qu apres coup.
    Rend {nom, tot, used} en octets, ou None si aucun volume NTFS n est trouve."""
    with open(chemin, "rb") as f:
        def lit(pos, n):
            f.seek(pos)
            return f.read(n)

        debuts = []
        if lit(512, 8) == b"EFI PART":
            tete = lit(512, 92)
            lba, nb, taille = struct.unpack_from("<QII", tete, 72)
            table = lit(lba * 512, nb * taille)
            for i in range(nb):
                e = table[i * taille:(i + 1) * taille]
                if len(e) == taille and e[:16] != b"\0" * 16:
                    debuts.append(struct.unpack_from("<Q", e, 32)[0] * 512)
        else:
            mbr = lit(0, 512)
            for i in range(4):
                e = mbr[446 + 16 * i:462 + 16 * i]
                if len(e) == 16 and e[4] == 0x07:
                    debuts.append(struct.unpack_from("<I", e, 8)[0] * 512)
        for p in debuts:
            boot = lit(p, 512)
            if boot[3:11] != b"NTFS    ":
                continue
            bps = struct.unpack_from("<H", boot, 0x0B)[0]
            spc = boot[0x0D] if boot[0x0D] <= 0x80 else 1 << (256 - boot[0x0D])
            amas = bps * spc
            total = struct.unpack_from("<Q", boot, 0x28)[0] // spc
            mft = struct.unpack_from("<Q", boot, 0x30)[0]
            cpr = struct.unpack_from("<b", boot, 0x40)[0]
            taille_rec = cpr * amas if cpr > 0 else 1 << (-cpr)

            def enregistrement(n):
                r = bytearray(lit(p + mft * amas + n * taille_rec, taille_rec))
                if r[:4] != b"FILE":
                    return b""
                # Correctifs de fin de secteur (« update sequence ») a remettre.
                ofs, nb_usa = struct.unpack_from("<HH", r, 4)
                for i in range(1, nb_usa):
                    r[i * bps - 2:i * bps] = r[ofs + 2 * i:ofs + 2 * i + 2]
                return bytes(r)

            def attributs(r):
                pos = struct.unpack_from("<H", r, 0x14)[0] if len(r) > 0x16 else len(r)
                while pos + 8 <= len(r):
                    typ, lg = struct.unpack_from("<II", r, pos)
                    if typ == 0xFFFFFFFF or lg == 0:
                        return
                    yield typ, r[pos:pos + lg]
                    pos += lg

            nom = ""
            for typ, a in attributs(enregistrement(3)):           # $Volume
                if typ == 0x60 and a[8] == 0:                     # $VOLUME_NAME, residant
                    lg, ofs = struct.unpack_from("<IH", a, 0x10)
                    nom = a[ofs:ofs + lg].decode("utf-16-le", "replace")
            for typ, a in attributs(enregistrement(6)):           # $Bitmap
                if typ != 0x80 or a[8] != 1:                      # $DATA, non residant
                    continue
                i = struct.unpack_from("<H", a, 0x20)[0]
                reel = struct.unpack_from("<Q", a, 0x30)[0]
                lcn, utilises, lus = 0, 0, 0
                while i < len(a) and a[i] and lus < reel:
                    nl, no = a[i] & 0x0F, a[i] >> 4
                    longueur = int.from_bytes(a[i + 1:i + 1 + nl], "little")
                    lcn += int.from_bytes(a[i + 1 + nl:i + 1 + nl + no], "little", signed=True)
                    i += 1 + nl + no
                    reste, pos = min(longueur * amas, reel - lus), p + lcn * amas
                    while reste > 0:
                        bloc = lit(pos, min(reste, 1 << 20))
                        if not bloc:
                            break
                        utilises += int.from_bytes(bloc, "little").bit_count()
                        pos, reste, lus = pos + len(bloc), reste - len(bloc), lus + len(bloc)
                return {"nom": nom, "tot": total * amas, "used": utilises * amas}
    return None


def disques_iscsi(point, etat):
    """Chaque disque iSCSI du volume (un fichier « LUN » sous @iscsi) : sa taille,
    la place qu il prend sur le volume, et ce que Windows y occupe (voir
    `ntfs_occupation`). La carte de NTFS d un disque de 3 To pese 100 Mo : elle
    est relue au plus une fois par heure, ou des que le disque change de taille."""
    cache = etat.setdefault("iscsi", {})
    res = []
    for f in sorted(glob.glob(os.path.join(point, "@iscsi", "LUN", "*", "*", "LUN"))):
        try:
            st = os.stat(f)
        except OSError:
            continue
        c = cache.get(f) or {}
        if c.get("taille") != st.st_size or MAINTENANT - c.get("t", 0) >= 3600:
            try:
                o = ntfs_occupation(f)
            except (OSError, struct.error, ValueError, IndexError) as e:
                note("iscsi : disque %s illisible (%s)" % (os.path.basename(os.path.dirname(f))[:8], e))
                o = None
            c = {"t": int(MAINTENANT), "taille": st.st_size, "o": o}
            cache[f] = c
        o = c.get("o") or {}
        res.append({"id": os.path.basename(os.path.dirname(f))[:8],
                    "type": os.path.basename(os.path.dirname(os.path.dirname(f))),
                    "tot": st.st_size, "alloc": st.st_blocks * 512,
                    "nom": o.get("nom", ""), "fs": o.get("tot"), "used": o.get("used")})
    for f in [f for f in cache if not os.path.exists(f)]:
        del cache[f]
    return res


def btrfs_erreurs(point, etat):
    c = etat.get("btrfs", {}).get(point)
    if c and MAINTENANT - c["t"] < 600:
        return c["v"]
    sortie = cmd(["btrfs", "device", "stats", point])
    if not sortie:
        note("btrfs : statistiques illisibles (root ?)")
        return None
    v = sum(int(x) for x in re.findall(r"\s(\d+)\s*$", sortie, re.M))
    etat.setdefault("btrfs", {})[point] = {"t": MAINTENANT, "v": v}
    return v


# ---------------------------------------------------------------- detail des disques
def smart_json(ctrl):
    """`smartctl -j -a` d un controleur NVMe (root).
    ⚠️ LE CODE DE RETOUR EST UN MASQUE DE BITS, non nul des que le journal
    d erreurs du disque contient une entree, ce qui est courant et benin :
    `cmd()` aurait jete toute la sortie."""
    try:
        r = subprocess.run(["smartctl", "-j", "-a", "/dev/" + ctrl], capture_output=True, text=True, timeout=20)
        return json.loads(r.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def sondes(ctrl):
    """Sondes de temperature d un disque et ses seuils d alerte et critique,
    lus dans hwmon (sans root). Le seuil vient de la sonde « Composite »."""
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        if os.path.basename(os.path.realpath(os.path.join(h, "device"))) != ctrl:
            continue
        capt = []
        for f in sorted(glob.glob(os.path.join(h, "temp*_input")), key=lambda f: int(re.sub(r"\D", "", os.path.basename(f)) or 0)):
            v = entier(f)
            if v > 0:
                capt.append([lire(f.replace("_input", "_label")).strip() or os.path.basename(f)[:-6], round(v / 1000)])
        return capt, [round(entier(os.path.join(h, "temp1_max")) / 1000) or None,
                      round(entier(os.path.join(h, "temp1_crit")) / 1000) or None]
    return [], [None, None]


def partitions(ctrl):
    """Partitions du disque et ce qu elles portent (RAID, volume, montage)."""
    try:
        a = json.loads(cmd(["lsblk", "-J", "-b", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT",
                            "/dev/%sn1" % ctrl]) or "{}")
    except ValueError:
        return []
    out = []

    def porte(n):
        l = []
        for c in n.get("children") or []:
            l.append({"n": c.get("name"), "t": c.get("type"), "fs": c.get("fstype"), "m": c.get("mountpoint")})
            l += porte(c)
        return l
    for b in a.get("blockdevices", []):
        for p in b.get("children") or []:
            out.append({"n": p.get("name"), "o": int(p.get("size") or 0), "fs": p.get("fstype"),
                        "m": p.get("mountpoint"), "sur": porte(p)})
    return out


def disques(etat):
    """Detail de chaque SSD pour sa fenetre (05/10/2026) : bilan SMART complet,
    sondes et seuils de temperature, liaison PCIe, partitions, et le rythme
    d ecriture tire d un releve par heure garde dans l etat (huit jours).
    SMART bouge lentement : relu toutes les 10 minutes, pas a chaque passage.
    Les cles sont les SLOTS (`nvme-slots.sh`), comme smart.json et les
    colonnes de temperature de l historique."""
    c = etat.get("disq_c")
    if c and MAINTENANT - c.get("t", 0) < 600:
        return c["v"]
    sl = slots()
    hist = etat.setdefault("disq_h", {})
    out = {}
    for d in sorted(glob.glob("/sys/class/nvme/nvme[0-9]*")):
        ctrl = os.path.basename(d)
        n = sl.get(ctrl, ctrl)
        s = smart_json(ctrl)
        h = s.get("nvme_smart_health_information_log") or {}
        if not h:
            note("disques : SMART illisible pour %s (root ?)" % ctrl)
        w = int(h.get("data_units_written") or 0) * 512000      # unite NVMe : 1 000 blocs de 512 o
        r = int(h.get("data_units_read") or 0) * 512000
        rel = hist.setdefault(n, [])
        if w and (not rel or MAINTENANT - rel[-1][0] >= 3600):
            rel.append([int(MAINTENANT), w, r])
            del rel[:-200]

        def rythme(age):
            vieux = [x for x in rel if MAINTENANT - x[0] >= age]
            if not vieux or not w:
                return None
            x = vieux[-1]
            return round((w - x[1]) / ((MAINTENANT - x[0]) / 86400))
        capt, seuils = sondes(ctrl)
        out[n] = {
            "ctrl": ctrl,
            "fw": (s.get("firmware_version") or lire(d + "/firmware_rev")).strip(),
            "ok": (s.get("smart_status") or {}).get("passed"),
            "lien": [lire(d + "/device/current_link_speed").strip(), lire(d + "/device/current_link_width").strip(),
                     lire(d + "/device/max_link_speed").strip(), lire(d + "/device/max_link_width").strip()],
            "seuils": seuils, "capt": capt,
            "h": {"cw": h.get("critical_warning"), "spare": h.get("available_spare"),
                  "spare_min": h.get("available_spare_threshold"), "usure": h.get("percentage_used"),
                  "ecrit": w or None, "lu": r or None, "occupe": h.get("controller_busy_time"),
                  "cycles": h.get("power_cycles"), "heures": h.get("power_on_hours"),
                  "brutaux": h.get("unsafe_shutdowns"), "err_media": h.get("media_errors"),
                  "err_journal": h.get("num_err_log_entries"),
                  "t_alerte": h.get("warning_temp_time"), "t_crit": h.get("critical_comp_time")},
            "rythme": {"j1": rythme(86400), "j7": rythme(7 * 86400)},
            "parts": partitions(ctrl),
        }
    etat["disq_c"] = {"t": MAINTENANT, "v": out}
    return out


def sous_volumes(point):
    """Sous-volumes btrfs du volume, chemins relatifs a sa racine, SANS les
    instantanes : un instantane partage ses donnees avec l original, les
    compter les ferait payer deux fois. Root seulement."""
    def chemins(opts):
        l = set()
        for x in cmd(["btrfs", "subvolume", "list"] + opts + [point], delai=60).splitlines():
            m = re.search(r" path (.+)$", x)
            if m:
                l.add(m.group(1).replace("<FS_TREE>/", ""))
        return l
    tous = chemins([])
    if not tous:
        note("espace : sous-volumes btrfs illisibles (root ?)")
    return sorted(c for c in tous - chemins(["-s"]) if os.path.isdir(os.path.join(point, c)))


def du(chemin):
    """Octets occupes sous `chemin`, sans sortir de son systeme de fichiers.
    ⚠️ LE CODE DE RETOUR EST IGNORE : `du` rend 1 des qu un fichier disparait
    pendant le parcours, ce qui arrive sans cesse sous Docker, et `cmd()` jetait
    alors tout le resultat : le poste tombait a zero."""
    try:
        r = subprocess.run(["du", "-sx", "-B1", chemin], capture_output=True, text=True, timeout=3600)
        return int(r.stdout.split()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return 0


def btrfs_df(point):
    """Occupation interne d un volume btrfs, en octets : donnees, metadonnees et
    zone systeme, COPIES COMPRISES (DUP ou RAID 1 : deux exemplaires). La somme
    retombe exactement sur l occupation de `statvfs`, a la reserve pres. Sans
    root (verifie le 06/10/2026)."""
    o = {}
    for l in cmd(["btrfs", "filesystem", "df", "-b", point]).splitlines():
        m = re.match(r"(\w+), (\w+): total=(\d+), used=(\d+)", l.strip())
        k = {"Data": "data", "Metadata": "meta", "System": "sys"}.get(m.group(1)) if m else None
        if k:
            n = {"DUP": 2, "RAID1": 2, "RAID10": 2, "RAID1C3": 3, "RAID1C4": 4}.get(m.group(2).upper(), 1)
            o[k] = int(m.group(4)) * (1 if k == "data" else n)
    return o


def du_detail(chemin):
    """Taille de `chemin` et de chacun de ses enfants directs, fichiers compris,
    en UN SEUL parcours : un fichier a plusieurs noms (lien physique) n y est
    compte qu une fois, dans le premier dossier rencontre, et la somme des
    enfants retombe exactement sur le total.
    ⚠️ C est pourquoi « torrents » peut paraitre presque vide : ses fichiers
    sont aussi ceux de Films et Series, poses par Radarr et Sonarr en liens
    physiques. Chaque dossier est donc AUSSI mesure seul ; l ecart, `p`, est ce
    qu il partage avec un dossier deja compte. Mesure seule limitee aux
    dossiers qui ont au plus 40 sous-dossiers, pour garder la nuit courte."""
    tot, enf = 0, []
    try:
        r = subprocess.run(["du", "-x", "-a", "-B1", "-d", "1", chemin], capture_output=True, text=True, timeout=3600)
    except (OSError, subprocess.SubprocessError):
        return 0, []
    for l in r.stdout.splitlines():
        o, _, p = l.partition("\t")
        try:
            o = int(o)
        except ValueError:
            continue
        if p.rstrip("/") == chemin.rstrip("/"):
            tot = o
        else:
            enf.append({"n": os.path.basename(p), "o": o})
    reps = [e for e in enf if os.path.isdir(os.path.join(chemin, e["n"]))]
    if len(reps) <= 40:
        for e in reps:
            p = du(os.path.join(chemin, e["n"])) - e["o"]
            if p >= 1e9:
                e["p"] = p
    return tot, enf


def mesure_nuit():
    """Place prise par chaque grand dossier du volume (`du`, une fois par nuit :
    parcourir des teraoctets coute cher). Les postes viennent de `systeme.conf`.
    Les dossiers systeme d UGOS, ceux qui commencent par @, vont dans
    « applications » s ils ne sont pas nommes ailleurs.
    ⚠️ `du -x` S ARRETE AU BORD DE CHAQUE SOUS-VOLUME BTRFS, qui a son propre
    numero de peripherique. Le disque iSCSI de 3 To (un fichier « thick » dans
    @iscsi/LUN/thick/<id>/, sous-volume a part) etait donc ignore : 21 Go
    comptes, ceux de deux fichiers de test oublies (05/10/2026). Chaque
    sous-volume est maintenant mesure a part, en gardant `-x` : sans lui, `du`
    entrerait dans les montages des conteneurs (@docker/overlay2/*/merged) et
    compterait chaque image une seconde fois."""
    point = CONF.get("stockage", "volume", fallback="/volume1")
    postes = {k: liste("espace", k) for k in ("medias", "partages", "cameras", "iscsi", "docker")} \
        if CONF.has_section("espace") else {}
    nommes = {d for l in postes.values() for d in l}
    try:
        dossiers = os.listdir(point)
    except OSError:
        return
    postes["applis"] = [d for d in dossiers if d.startswith("@") and d not in nommes]
    sv = sous_volumes(point)
    res, det = {}, {}
    for k, l in postes.items():
        tot, dossiers_k = 0, []
        for d in l:
            t, enf = du_detail(os.path.join(point, d))
            # Les sous-volumes que `du -x` a sautes : chacun rejoint l enfant
            # dont il descend (@home/<compte> -> « <compte> », @iscsi/LUN/thick/<id> ->
            # « LUN »), ou devient un enfant s il n y en avait pas.
            for s in [s for s in sv if s.startswith(d + "/")]:
                o = du(os.path.join(point, s))
                t += o
                tete = s[len(d) + 1:].split("/")[0]
                e = next((x for x in enf if x["n"] == tete), None)
                if e:
                    e["o"] += o
                else:
                    enf.append({"n": tete, "o": o})
            tot += t
            enf.sort(key=lambda x: -x["o"])
            if len(enf) > 15:
                reste = enf[14:]
                enf = enf[:14] + [{"n": "%d autres" % len(reste), "o": sum(x["o"] for x in reste), "g": 1}]
            dossiers_k.append({"n": d, "o": t, "l": enf})
        res[k] = tot
        det[k] = sorted(dossiers_k, key=lambda x: -x["o"])
    # Ce que la carte range dans « Autres » : les entrees de premier niveau que
    # ni un poste ni la regle des « @ » ne reclament, et ce que btrfs garde en
    # donnees au moment de la mesure (pour l ecart avec `du`, voir `stockage`).
    nc = [{"n": d, "o": du(os.path.join(point, d))} for d in sorted(dossiers)
          if not d.startswith("@") and d not in nommes]
    df = btrfs_df(point)
    snap = len([x for x in cmd(["btrfs", "subvolume", "list", "-s", point], delai=60).splitlines() if " path " in x])
    # Le disque systeme : le contenu de chaque partition, un niveau.
    sysd = {}
    for m in (liste("stockage", "systeme") or ["/rootfs", "/boot", "/overlay"]) \
            + (liste("stockage", "applications") or ["/ugreen"]):
        enf = du_detail(m)[1]
        enf.sort(key=lambda x: -x["o"])
        sysd[m] = enf[:14] + ([{"n": "%d autres" % (len(enf) - 14), "o": sum(x["o"] for x in enf[14:]), "g": 1}]
                              if len(enf) > 15 else enf[14:15])
    if ESSAI:
        print(json.dumps({"non_classes": nc, "btrfs": df, "instantanes": snap,
                          "systeme": {m: [[x["n"], round(x["o"] / 1e6)] for x in l[:8]] for m, l in sysd.items()}},
                         ensure_ascii=False, indent=1))
        print(json.dumps({"sous_volumes": sv, "postes_go": {k: round(v / 1e9, 1) for k, v in res.items()},
                          "detail_go": {k: [[d["n"], round(d["o"] / 1e9, 1),
                                             [[e["n"], round(e["o"] / 1e9, 1)] + ([round(e["p"] / 1e9, 1)] if e.get("p") else [])
                                              for e in d["l"] if e["o"] >= 1e9]] for d in l]
                                        for k, l in det.items()},
                          "problemes": PROBLEMES}, ensure_ascii=False, indent=1))
        return
    ecrire(NUIT, {"t": MAINTENANT, "parts": res, "det": det, "nc": nc, "data": df.get("data"),
                  "snap": snap, "sys": sysd})


def stockage(etat):
    sl = slots()
    roles, grappes = {}, []
    nuit, nuit_j = {}, {}
    try:
        nuit_j = json.loads(lire(NUIT) or "{}")
        nuit = nuit_j.get("parts", {})
    except ValueError:
        pass
    # Les grappes RAID logicielles et le volume qu elles portent.
    arbre = {}
    try:
        arbre = json.loads(cmd(["lsblk", "-J", "-b", "-o", "NAME,TYPE,MOUNTPOINT,SIZE"]) or "{}")
    except ValueError:
        pass

    def descendre(noeud, nom):
        if noeud.get("name") == nom:
            return noeud
        for c in noeud.get("children", []) or []:
            r = descendre(c, nom)
            if r:
                return r
        return None

    def premier_montage(noeud):
        if noeud.get("mountpoint"):
            return noeud["mountpoint"]
        for c in noeud.get("children", []) or []:
            r = premier_montage(c)
            if r:
                return r
        return None

    for md in sorted(glob.glob("/sys/block/md*/md")):
        nom = md.split("/")[3]
        membres = [disque(x) for x in os.listdir(os.path.join(os.path.dirname(md), "slaves"))]
        membres = [sl.get(x, x) for x in membres if x]
        att = entier(md + "/raid_disks")
        n = att - entier(md + "/degraded")
        point = None
        for b in arbre.get("blockdevices", []):
            r = descendre(b, nom)
            if r:
                point = premier_montage(r)
                break
        if not point:
            continue
        _, fs = montage(point)
        tot, used = occupe(point)
        parts = {k: v for k, v in nuit.items() if v > 0}
        principal = point == CONF.get("stockage", "volume", fallback="/volume1")
        luns = disques_iscsi(point, etat) if principal else []
        # ⚠️ LE POSTE iSCSI EST MESURE EN DIRECT (09/10/2026) : quelques gros
        # fichiers, lus en un instant. Pris a la mesure de nuit, un disque cree
        # dans la journee passait jusqu au lendemain dans « autres » (1,5 To le
        # 09/10), et un disque supprime y laissait un trou.
        if nuit and principal and "iscsi" in nuit:
            parts["iscsi"] = sum(alloue(os.path.join(point, d)) for d in liste("espace", "iscsi"))
            if not parts["iscsi"]:
                del parts["iscsi"]
        if nuit:
            # ⚠️ LES MEDIAS SONT MESURES, PLUS DEDUITS. Calcules comme le reste
            # de l occupation, ils absorbaient tout ce qu un autre poste
            # manquait : le disque iSCSI de 3 To y passait, et les medias
            # affichaient 4,5 To pour 0,9 reel (05/10/2026). Le reste va
            # maintenant dans « autres » : dossiers non classes, metadonnees.
            reste = used - sum(parts.values())
            if reste > 0:
                parts["autres"] = reste
        else:
            parts = {"autres": used}      # avant la premiere mesure de nuit
        g = {"nom": "Volume " + re.sub(r"\D", "", point) if re.search(r"\d", point) else point,
             "raid": lire(md + "/level").strip(), "fs": fs, "n": n, "att": att,
             "disques": membres, "err": btrfs_erreurs(point, etat) if fs == "btrfs" else None,
             "esp": {"tot": tot, "used": used, "parts": parts}}
        if luns:
            g["esp"]["iscsi"] = luns
        # Le detail dossier par dossier, pour la fenetre de l espace : seulement
        # pour le volume que mesure la nuit.
        if nuit_j.get("det") and principal:
            g["esp"]["det"] = nuit_j["det"]
            g["esp"]["mesure"] = int(nuit_j.get("t") or 0)
            # « Autres », decompose (06/10/2026). Ce que `du` ne voit pas, d apres
            # btrfs lui-meme : les metadonnees (en double), la reserve, et l ecart
            # entre les donnees que btrfs garde et celles que `du` trouve dans les
            # fichiers, fige a la mesure de nuit : des blocs conserves par la copie
            # sur ecriture quand un gros fichier est reecrit par morceaux (disque
            # iSCSI, torrents), ou des instantanes. Le reste est ce qui a ete
            # ecrit (ou efface) depuis la mesure.
            df = btrfs_df(point) if fs == "btrfs" else {}
            if df and nuit_j.get("data") is not None and "autres" in parts:
                meta = df.get("meta", 0) + df.get("sys", 0)
                reserve = max(0, used - df.get("data", 0) - meta)
                nc = nuit_j.get("nc") or []
                cow = max(0, nuit_j["data"] - sum(nuit.values()) - sum(x["o"] for x in nc))
                g["esp"]["autres"] = {"meta": meta, "reserve": reserve, "cow": cow, "snap": nuit_j.get("snap", 0),
                                      "nc": nc, "depuis": parts["autres"] - meta - reserve - cow - sum(x["o"] for x in nc)}
        grappes.append(g)
        for x in membres:
            roles[x] = "donnees"
    # Le disque systeme : celui qui porte la racine.
    dev, _ = montage(CONF.get("stockage", "racine", fallback="/rootfs"))
    if dev:
        c = disque(dev)
        s = sl.get(c, c)
        roles[s] = "systeme"
        taille = 0
        for b in arbre.get("blockdevices", []):
            if b.get("name", "").startswith(c + "n"):
                taille = int(b.get("size") or 0)
        m_sys = liste("stockage", "systeme") or ["/rootfs", "/boot", "/overlay"]
        m_app = liste("stockage", "applications") or ["/ugreen"]
        sw = swaps()
        # ⚠️ UN FICHIER D ECHANGE POSE SUR UNE PARTITION DU SYSTEME occupe cette
        # partition : UGOS en met un de 4 Go dans /overlay, qui etait compte en
        # « systeme » (4 Go sur 7,7, releve le 06/10/2026). Il passe en swap.
        def fichiers_sw(m):
            l = []
            for x in sw:
                if x["n"] == "fichier" and x["chemin"].startswith(m.rstrip("/") + "/"):
                    try:
                        l.append((x["chemin"], os.stat(x["chemin"]).st_blocks * 512))
                    except OSError:
                        l.append((x["chemin"], x["size"] * MO))
            return l
        sdet = nuit_j.get("sys") or {}

        def entree(m):
            fs_ = fichiers_sw(m)
            o = occupe(m)[1] - sum(t for _, t in fs_)
            base = {os.path.basename(ch) for ch, _ in fs_}
            l = [x for x in sdet.get(m, []) if x["n"] not in base]
            reste = o - sum(x["o"] for x in l)
            if l and reste >= 100 * MO:
                l.append({"n": "structures du système de fichiers", "o": reste, "g": 1})
            return {"n": m, "o": o, "l": l}
        dsys, dapp = [entree(m) for m in m_sys], [entree(m) for m in m_app]
        dswap = [{"n": "partition " + os.path.basename(x["chemin"]), "o": x["size"] * MO}
                 for x in sw if x["n"] == "ssd" and c in x["chemin"]]
        dswap += [{"n": "fichier " + ch, "o": t} for m in m_sys + m_app for ch, t in fichiers_sw(m)]
        sys_parts = {"systeme": sum(x["o"] for x in dsys), "applis": sum(x["o"] for x in dapp),
                     "swap": sum(x["o"] for x in dswap)}
        grappes.append({"nom": "Système", "sys": True, "disques": [s],
                        "esp": {"tot": taille, "parts": {k: v for k, v in sys_parts.items() if v > 0},
                                "det": {"systeme": dsys, "applis": dapp, "swap": dswap},
                                "mesure": int(nuit_j.get("t") or 0) if sdet else 0}})
    # Emplacements de DONNEES : le disque systeme a le sien, a part (DXP480T
    # Plus : quatre M.2 pour les donnees, plus celui du systeme).
    tot_slots = CONF.getint("stockage", "emplacements", fallback=4)
    donnees = len([x for x in sl.values() if roles.get(x) != "systeme"])
    return {"grappes": grappes, "roles": roles,
            "slots": {"tot": tot_slots, "libres": max(0, tot_slots - donnees)}}


# ---------------------------------------------------------------- fankarr
def fankarr(etat):
    """Ce que FanKarr a telecharge (06/10/2026, demande : « des pastilles
    comme Sonarr et Radarr »). FanKarr n a pas d API simple a interroger, mais
    ses fichiers de suivi disent tout : `organized.json`, chaque episode importe
    avec son chemin ; `rss-synced.json`, les series suivies. Les telechargements
    EN COURS se comptent dans qBittorrent, par sa categorie (reglage `category`
    de FanKarr) : un torrent importe est supprime (`deleteTorrentOnMove`), il ne
    reste donc que ceux qui n ont pas fini. On lit les `.fastresume` sur disque,
    sans identifiant qBittorrent.
    Toutes les 10 minutes : rien de tout cela ne bouge vite."""
    c = etat.get("fankarr")
    if c and MAINTENANT - c.get("t", 0) < 600:
        return c["v"]
    rep = CONF.get("fankarr", "config", fallback="/volume1/docker/arr/fankarr/config")
    data = CONF.get("fankarr", "data", fallback="/volume1/Jellyfin")
    bt = CONF.get("fankarr", "bt_backup", fallback="/volume1/docker/arr/qbittorrent/config/qBittorrent/BT_backup")
    try:
        org = json.loads(lire(os.path.join(rep, "organized.json")) or "{}")
    except ValueError:
        org = {}
    if not org:
        note("fankarr : organized.json illisible")
        return None
    eps = [e for v in org.values() if isinstance(v, dict) for e in v.values() if isinstance(e, dict)]
    taille, absents, dernier = 0, 0, ""
    for e in eps:
        p = e.get("dest_path") or ""
        if p.startswith("/data/"):
            p = os.path.join(data, p[len("/data/"):])      # chemin vu par le conteneur -> NAS
        try:
            taille += os.stat(p).st_size
        except OSError:
            absents += 1
        dernier = max(dernier, e.get("at") or "")
    try:
        series = [x.get("serieName") for x in json.loads(lire(os.path.join(rep, "rss-synced.json")) or "{}").values()]
    except (ValueError, AttributeError):
        series = []
    try:
        cat = json.loads(lire(os.path.join(rep, "settings.json")) or "{}").get("category") or "fankai"
    except ValueError:
        cat = "fankai"
    motif = ("12:qBt-category%d:%s" % (len(cat.encode()), cat)).encode()
    cours = 0
    for f in glob.glob(os.path.join(bt, "*.fastresume")):
        try:
            with open(f, "rb") as h:
                cours += motif in h.read()
        except OSError:
            pass
    try:                                   # horodatage en UTC (« …Z ») : timegm, pas mktime
        t = calendar.timegm(time.strptime(dernier[:19], "%Y-%m-%dT%H:%M:%S")) if dernier else 0
    except ValueError:
        t = 0
    v = {"ep": len(eps), "o": taille, "absents": absents, "series": [s for s in series if s],
         "cours": cours, "dernier": t}
    etat["fankarr"] = {"t": MAINTENANT, "v": v}
    return v


# ---------------------------------------------------------------- kuma
def http_json(url):
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None


def utc(s):
    """« 2026-10-05 18:11:24.525 », heure UTC comme Kuma l ecrit."""
    import calendar
    try:
        return calendar.timegm(time.strptime(s[:19], "%Y-%m-%d %H:%M:%S"))
    except (ValueError, TypeError):
        return None


def kuma(etat):
    """Periodes hors ligne (0) ou en attente (2) de CHAQUE sonde sur 7 jours,
    pour que l infobulle du ruban nomme les sondes en cause (05/10/2026).
    La page de statut ne rend que les 100 derniers battements de chaque sonde,
    soit 1 h 40 environ : c est le passage de chaque minute qui accumule les
    7 jours. Un battement en echec vaut jusqu au battement suivant ; les
    periodes revues d un passage a l autre se fondent, rien n est compte deux
    fois.
    ⚠️ 7 JOURS ET NON PLUS 24 H (18/10/2026) : le ruban a aussi une vue « 7 j »,
    dont les cases rouges ou ambre ne nommaient personne au-dela d un jour."""
    base = CONF.get("kuma", "url", fallback="")
    page = CONF.get("kuma", "page", fallback="")
    if not base or not page:
        return None
    hb = http_json(base + "/api/status-page/heartbeat/" + page)
    sp = http_json(base + "/api/status-page/" + page)
    if not hb or not sp:
        note("kuma : page de statut injoignable")
        return None
    noms = {}
    for g in sp.get("publicGroupList", []):
        gn = re.sub(r"^[^\w*]+", "", g.get("name", "")).strip()
        for m in g.get("monitorList", []):
            noms[str(m["id"])] = (m.get("name", "?"), gn)
    st = etat.setdefault("kuma", {})
    debut = MAINTENANT - 7 * 86400
    for mid, b in (hb.get("heartbeatList") or {}).items():
        for i, x in enumerate(b):
            if x.get("status") not in (0, 2):
                continue
            t0 = utc(x.get("time"))
            t1 = utc(b[i + 1].get("time")) if i + 1 < len(b) else MAINTENANT
            if t0 is None or t1 is None:
                continue
            st.setdefault(mid, {}).setdefault(str(x["status"]), []).append([t0, max(t0 + 1, t1)])
    inc = []
    for mid, par in list(st.items()):
        for s, l in list(par.items()):
            fondues = []
            for a, z in sorted(p for p in l if p[1] >= debut):
                if fondues and a <= fondues[-1][1] + 5:
                    fondues[-1][1] = max(fondues[-1][1], z)
                else:
                    fondues.append([a, z])
            par[s] = fondues
            n, g = noms.get(mid, ("sonde " + mid, ""))
            inc += [{"n": n, "g": g, "s": int(s), "t0": int(a), "t1": int(z)} for a, z in fondues]
        if not any(par.values()):
            del st[mid]
    return {"inc": inc}


# ---------------------------------------------------------------- sauvegarde
def sauvegarde():
    """Compte rendu ecrit par `nas-backup.sh` apres chaque copie reussie."""
    try:
        return json.loads(lire(SAUVEGARDE) or "null")
    except ValueError:
        return None


# ---------------------------------------------------------------- journal
JOURNAL_JOURS = 7
JOURNAL_MAX = 400          # une rafale ne doit pas faire gonfler le fichier
WWW = os.path.join(ICI, "www")


def lire_json(chemin):
    try:
        return json.loads(lire(chemin) or "null")
    except ValueError:
        return None


def duree_fr(s):
    m = int(round(s / 60))
    if m < 1:
        return "moins d'une minute"
    if m < 60:
        return "%d min" % m
    return "%d h %02d" % (m // 60, m % 60)


def taille_fr(o):
    return ("%.1f Go" % (o / 1e9)).replace(".", ",") if o >= 1e9 else "%d Mo" % round(o / 1e6)


def journal(etat, out):
    """Les evenements des 7 derniers jours, pour la carte Journal (09/10/2026).

    DEUX SORTES DE SOURCES. Celles qui GARDENT LEUR HISTOIRE (mises a jour,
    conteneurs relances, processus tues, sondes Kuma, connexions depuis
    Internet, sauvegarde, demarrage du NAS) sont relues a chaque passage : chaque
    evenement porte une CLE, une cle deja connue n est pas ajoutee deux fois,
    seulement mise a jour (la duree d une coupure en cours, le compte d une
    rafale). Le journal se remplit donc des le premier passage.
    Les autres ne donnent qu un ETAT (site, VPN, Internet, lien, vue
    d UptimeRobot, conteneurs en marche) : on note leurs CHANGEMENTS d un
    passage a l autre, et le premier passage ne fait que les relever.

    Un evenement : [heure, categorie, texte, niveau], niveau `ok` (retour a la
    normale, reussite), `in` (information), `wn` (incident) ou `cr` (panne).
    """
    garde = JOURNAL_JOURS * 86400
    j = {e["k"]: e for e in etat.get("journal", []) if MAINTENANT - e["t"] < garde}
    prec = etat.setdefault("jprec", {})

    def ev(cle, t, cat, texte, niv="in", cpt=None):
        if t is None or MAINTENANT - t >= garde:
            return
        # Un compte qui baisse est une fenetre de 24 h qui glisse, pas une
        # rafale qui diminue : on garde le plus grand.
        if cpt is not None and cle in j and j[cle].get("m", 0) >= cpt:
            return
        j[cle] = {"k": cle, "t": int(t), "c": cat, "x": texte, "n": niv}
        if cpt is not None:
            j[cle]["m"] = cpt

    def bascule(nom, val, cat, panne, retour, niv_panne="cr"):
        """Un etat vrai (en marche) ou faux (en panne) : evenement au changement."""
        if val is None:
            return
        val = bool(val)
        avant = prec.get(nom)
        prec[nom] = val
        if avant is None or avant == val:
            return
        if val:
            ev("%s:%d" % (nom, MAINTENANT), MAINTENANT, cat, retour, "ok")
        else:
            ev("%s:%d" % (nom, MAINTENANT), MAINTENANT, cat, panne, niv_panne)

    # --- Demarrage du NAS : l heure de demarrage du noyau.
    m = re.search(r"^btime (\d+)", lire("/proc/stat"), flags=re.M)
    if m:
        ev("boot:" + m.group(1), int(m.group(1)), "nas", "Le NAS a démarré", "wn")

    # --- Processus tues faute de memoire (voir `cgroups`).
    for t, nom, n in etat.get("oom_ev", []):
        ev("oom:%d:%s" % (t, nom), t, "memoire",
           "Processus tué faute de mémoire : %s%s" % (nom, " (×%d)" % n if n > 1 else ""), "wn")

    # --- Conteneurs relances par Docker apres un arret (containers.sh, 24 h).
    for e in (lire_json(os.path.join(WWW, "containers.json")) or {}).get("ev") or []:
        if e.get("t") and e.get("n"):
            ev("rs:%d:%s" % (e["t"], e["n"]), e["t"], "conteneur", "%s a redémarré après un arrêt" % e["n"], "wn")

    # --- Conteneurs arretes ou demarres d un passage a l autre. Au-dela de
    # cinq a la fois (Docker relance, redemarrage), une seule ligne.
    vivants = sorted(x for x in cmd(["docker", "ps", "--format", "{{.Names}}"]).split() if x)
    if vivants:                           # Docker muet : rien a comparer
        a = prec.get("conts")
        if a is not None:
            for l, mot, niv in ((sorted(set(a) - set(vivants)), "arrêté", "wn"),
                                (sorted(set(vivants) - set(a)), "démarré", "ok")):
                if len(l) > 5:
                    ev("%s:%d" % (mot, MAINTENANT), MAINTENANT, "conteneur",
                       "%d conteneurs %ss : %s…" % (len(l), mot, ", ".join(l[:3])), niv)
                for n in (l if len(l) <= 5 else []):
                    ev("%s:%d:%s" % (mot, MAINTENANT, n), MAINTENANT, "conteneur", "%s %s" % (n, mot), niv)
        prec["conts"] = vivants

    # --- Mises a jour : l historique de compose-auto-update (`maj.json`).
    def iso(s):
        try:
            return datetime.datetime.fromisoformat(s).timestamp()
        except (ValueError, TypeError):
            return None
    maj = lire_json(os.path.join(WWW, "maj.json")) or {}
    for nom, c in (maj.get("conteneurs") or {}).items():
        for h in (c or {}).get("historique") or []:
            t, quoi, det = iso(h.get("date")), h.get("evenement") or "", h.get("detail") or ""
            if quoi == "mis_a_jour":
                ev("maj:%s:%s" % (nom, h.get("date")), t, "maj", "%s mis à jour%s" % (nom, " (%s)" % det if det else ""), "ok")
            elif quoi:
                ev("maj:%s:%s" % (nom, h.get("date")), t, "maj",
                   "%s : %s%s" % (nom, quoi.replace("_", " "), " (%s)" % det if det else ""), "wn")
    dp = maj.get("derniere_passe") or {}
    if dp.get("fin"):
        ev("passe:" + dp["fin"], iso(dp["fin"]), "maj", "Passe des mises à jour : %s" % (dp.get("bilan") or "terminée"))

    # --- Sondes Kuma : chaque periode hors ligne (voir `kuma`).
    for p in (out.get("kuma") or {}).get("inc") or []:
        if p.get("s") != 0:
            continue
        en_cours = MAINTENANT - p["t1"] < 120
        ev("kuma:%s:%d" % (p["n"], p["t0"]), p["t0"], "sonde",
           "Sonde « %s » hors ligne %s %s" % (p["n"], "depuis" if en_cours else "pendant",
                                               duree_fr(p["t1"] - p["t0"])), "wn")

    # --- Site, port du VPN et vue d UptimeRobot, lus dans data.json.
    d = lire_json(os.path.join(WWW, "data.json")) or {}
    bascule("site", (d.get("site") or {}).get("ok"), "site", "Le site ne répond plus", "Le site répond de nouveau")
    bascule("vpn", (d.get("vpn") or {}).get("open"), "vpn",
            "Le port du VPN est injoignable", "Le port du VPN est de nouveau joignable")
    for mo in ((d.get("ur") or {}).get("m") or []):
        s = mo.get("s")
        bascule("ur:" + str(mo.get("h")), True if s == 2 else False if s in (8, 9) else None, "site",
                "%s injoignable vu d'Internet" % mo.get("h"), "%s de nouveau joignable vu d'Internet" % mo.get("h"))

    # --- Internet et lien local (sections de ce passage).
    w = out.get("wan")
    if w:
        bascule("wan", w.get("ok"), "reseau", "Connexion Internet coupée", "Connexion Internet rétablie")
        bu = w.get("boxup", -1)
        if bu >= 0 and prec.get("boxup", -1) > bu:
            ev("box:%d" % (MAINTENANT - bu), MAINTENANT - bu, "reseau", "La box a redémarré", "wn")
        # ⚠️ Pas retenu quand la box se tait (-1, `wan_minimal`) : un redemarrage
        # pendant le silence se voit au retour, l anciennete ayant baisse.
        if bu >= 0:
            prec["boxup"] = bu
    l = out.get("lan")
    if l:
        bascule("lan", l.get("up"), "reseau", "Lien réseau du NAS coupé", "Lien réseau du NAS rétabli")
        if prec.get("coup") is not None and l.get("coup", 0) > prec["coup"]:
            ev("coup:%d" % MAINTENANT, MAINTENANT, "reseau", "Le lien réseau est tombé puis remonté", "wn")
        prec["coup"] = l.get("coup", 0)

    # --- Sauvegarde et sa verification (compte rendu de nas-backup.sh).
    b = out.get("backup") or {}
    if b.get("t"):
        ev("bk:%d" % b["t"], b["t"], "sauvegarde", "Sauvegarde : %s ajoutés en %s"
           % (taille_fr(b.get("add") or 0), duree_fr(b.get("dur") or 0) if (b.get("dur") or 0) >= 60
              else "%d s" % (b.get("dur") or 0)), "ok")
    chk = b.get("chk") or {}
    if chk.get("t"):
        ev("chk:%d" % chk["t"], chk["t"], "sauvegarde", "Vérification des sauvegardes : %s"
           % ("réussie" if chk.get("ok") else "en échec"), "ok" if chk.get("ok") else "cr")

    # --- Connexions depuis Internet, par heure, machine, service et issue : une
    # force brute fait UNE ligne qui compte, pas six cents.
    a = out.get("acces") or {}
    geo = a.get("geo") or {}
    paquets = {}
    # ⚠️ LES SEPT PREMIERES VALEURS SEULEMENT (07/12/2026) : depuis le 06/12, une
    # connexion en porte onze (appareil, duree, session active, reseau). Lue
    # d un bloc, la liste faisait echouer tout le journal (« too many values to
    # unpack ») pendant une journee.
    for e in a.get("ev") or []:
        t, s, u, n, r, ok, x = e[:7]
        if not x:
            continue
        k = "acc:%d:%s:%s:%d" % (t // 3600, n, s, ok)
        p = paquets.setdefault(k, [t, s, n, ok, 0])
        p[0] = min(p[0], t)
        p[4] += 1
    for k, (t, s, n, ok, c) in paquets.items():
        g = geo.get(n)
        ou = " (%s)" % ", ".join(v for v in (g[2], g[1]) if v) if g and len(g) > 2 else ""
        ev(k, t, "acces", "%s %s depuis %s%s · %s" % (
            "%d connexions" % c if c > 1 else "Connexion", ("acceptées" if c > 1 else "acceptée") if ok
            else ("refusées" if c > 1 else "refusée"), n, ou, s), "wn" if ok else "in", cpt=c)

    l = sorted(j.values(), key=lambda e: -e["t"])[:JOURNAL_MAX]
    etat["journal"] = l
    return [[e["t"], e["c"], e["x"], e["n"]] for e in l]


# ---------------------------------------------------------------- ecriture
def ecrire(chemin, obj):
    """Ecriture ATOMIQUE : la page relit le fichier sans cesse, elle ne doit
    jamais tomber sur un JSON a moitie ecrit."""
    tmp = chemin + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.chmod(tmp, 0o644)
    os.replace(tmp, chemin)


VERROUS = []     # ⚠️ gardes jusqu a la fin : un verrou ramasse est un verrou relache


def verrouiller(nom):
    """Verrou exclusif sans attente : si un passage tourne encore, on sort."""
    v = open(os.path.join(ETAT_DIR, nom), "w")
    try:
        fcntl.flock(v, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        v.close()
        return None
    VERROUS.append(v)
    return v


def main():
    if not ESSAI:
        os.makedirs(ETAT_DIR, exist_ok=True)
    # ⚠️ LA MESURE DE NUIT A SON PROPRE VERROU ET NE FAIT QUE CELA. Parcourir
    # des teraoctets prend des minutes : sous le verrou commun, elle aurait
    # bloque tous les passages de la minute, et la page serait restee figee.
    if NUIT_DEMANDEE:
        v = verrouiller("verrou-nuit") if not ESSAI else True
        if v:
            mesure_nuit()
        return
    if not ESSAI and not verrouiller("verrou"):
        return                            # un passage tourne encore
    etat = charger_etat()
    out = {"t": int(MAINTENANT)}
    for cle, f in (("mem", lambda: memoire(etat)), ("fans", ventilateurs), ("lan", lambda: lien(etat)),
                   ("wan", lambda: internet(etat)), ("stock", lambda: stockage(etat)),
                   ("disq", lambda: disques(etat)), ("fankarr", lambda: fankarr(etat)),
                   ("backup", sauvegarde), ("kuma", lambda: kuma(etat))):
        try:
            out[cle] = f()
        except Exception as e:            # une section en panne n emporte pas les autres
            note("%s : %s" % (cle, e))
    try:
        out["secu"], out["acces"] = securite_acces(etat)
    except Exception as e:
        note("securite : %s" % e)
    # En DERNIER : le journal lit les sections de ce passage.
    try:
        out["journal"] = journal(etat, out)
    except Exception as e:
        note("journal : %s" % e)
    out["problemes"] = PROBLEMES
    if ESSAI:
        print(json.dumps(out, ensure_ascii=False, indent=1)[:20000])
        return
    ecrire(SORTIE, out)
    ecrire(ETAT, etat)


if __name__ == "__main__":
    main()
