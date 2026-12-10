#!/usr/bin/env python3
"""Bandes WSPR : change la bande de l'ATS Mini selon l'heure, pour suivre la propagation.

    bandes_wspr.py            fenêtre : planning horaire, bande actuelle, passage manuel
    bandes_wspr.py --service  planificateur (service systemd « bandes-wspr »)
    bandes_wspr.py --api [port]  API HTTP pour l'appli tablette (port 8078 par défaut)

Le poste est piloté par rigctld (service « rigctld-ats », 127.0.0.1:4532), partagé avec
WSJT-X réglé sur « Hamlib NET rigctl ». Les changements automatiques se font juste avant
un nouveau cycle WSPR (fin de minute impaire) pour ne jamais couper une réception.

Trois modes :
  - planifié : le planning est en heure locale ; chaque créneau dure jusqu'au début du
    suivant, le dernier de la journée se prolonge jusqu'au premier du lendemain ;
  - auto (propagation) : une liste de bandes pour la nuit et une pour le jour (lever et
    coucher du soleil calculés pour la station) ; le poste quitte une bande après N cycles
    WSPR (2 par défaut) où WSJT-X n'a rien décodé, après 1 h sinon, pour la suivante de la liste ;
  - rotation : les bandes cochées sont parcourues tour à tour, en changeant de bande
    tous les N cycles WSPR (un cycle = 2 min) ; une bande muette (aucun décodage en X cycles
    entiers, X < N, 0 = jamais) est quittée plus tôt.

Bouton « Pause émission » : à mettre avant d'émettre avec la station radio (antenne commune
ou proche : l'antenne de l'ATS Mini est débranchée). Plus aucun changement automatique de
bande, avertissement en quatre langues en haut de la fenêtre et dans l'API ; à la reprise,
les décomptes de la bande repartent de zéro (les cycles de la pause ne comptent pas).
"""

import datetime as dt
import json
import math
import os
import socket
import subprocess
import sys
import time
import urllib.request

CONFIG = os.path.expanduser("~/.config/bandes-wspr.json")
ETAT = os.path.expanduser("~/.local/state/bandes-wspr/etat.json")
RIGCTLD = ("127.0.0.1", 4532)
SERVICES = ["rigctld-ats", "calage-ats", "bandes-wspr"]
CALAGE = os.path.expanduser("~/.config/calage-ats.json")
ALL_WSPR = os.path.expanduser("~/.local/share/WSJT-X/ALL_WSPR.TXT")
STATION = (43.95, 6.88)      # latitude, longitude de la station (ici JN33KW) : à adapter

# Fréquences d'affichage WSPR (USB) en Hz, et limites des bandes pour reconnaître la bande.
BANDES = {
    "160m": (1836600, 1800000, 2000000),
    "80m": (3568600, 3500000, 3800000),
    "60m": (5287200, 5250000, 5450000),
    "40m": (7038600, 7000000, 7300000),
    "30m": (10138700, 10100000, 10150000),
    "20m": (14095600, 14000000, 14350000),
    "17m": (18104600, 18068000, 18168000),
    "15m": (21094600, 21000000, 21450000),
    "12m": (24924600, 24890000, 24990000),
    "10m": (28124600, 28000000, 29700000),
}

DEFAUT = {
    "auto": True,
    "creneaux": [
        {"debut": "07:30", "bande": "40m"},
        {"debut": "10:30", "bande": "20m"},
        {"debut": "15:30", "bande": "40m"},
        {"debut": "18:00", "bande": "80m"},
    ],
    "manuel": None,
    "manuel_n": 0,
    "suivante_n": 0,                        # bouton « Suivante » : bande suivante de la liste du mode
    "mode": "planifie",                     # « planifie » ou « propagation »
    "nuit": ["80m", "60m", "40m"],
    "jour": ["40m", "30m", "20m", "17m", "15m", "12m", "10m"],
    "vide_cycles": 2,                       # cycles WSPR (2 min) sans décodage : bande suivante
    "max_min": 60,                          # durée maximale sur une bande qui décode
    "rotation": ["40m", "30m", "20m"],      # mode rotation : bandes parcourues tour à tour
    "cycles": 5,                            # cycles WSPR (2 min) sur chaque bande
    "rot_vide": 2,                          # rotation : bande muette quittée après X cycles (0 = jamais)
    "pause_tx": False,                      # pause : la station radio émet, antenne de l'ATS Mini débranchée
}

# Avertissement affiché pendant la pause émission (fenêtre, API, pages web).
AVERTISSEMENT = {
    "fr": "Station WSPR en pause : la station radio est en émission, ce qui risque "
          "d'endommager le récepteur ATS Mini.",
    "en": "WSPR station paused: the radio station is transmitting, which could "
          "damage the ATS Mini receiver.",
    "it": "Stazione WSPR in pausa: la stazione radio è in trasmissione, il che potrebbe "
          "danneggiare il ricevitore ATS Mini.",
    "es": "Estación WSPR en pausa: la estación de radio está transmitiendo, lo que podría "
          "dañar el receptor ATS Mini.",
}


# ---------------------------------------------------------------- commun

def minutes(hhmm):
    h, m = hhmm.split(":")
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(hhmm)
    return h * 60 + m


def lire_config():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        cfg = json.loads(json.dumps(DEFAUT))
        ecrire_json(CONFIG, cfg)
    except (OSError, ValueError):
        cfg = json.loads(json.dumps(DEFAUT))
    for k, v in DEFAUT.items():
        cfg.setdefault(k, v)
    cfg["creneaux"] = sorted(
        (c for c in cfg["creneaux"] if c.get("bande") in BANDES and _heure_ok(c.get("debut"))),
        key=lambda c: minutes(c["debut"]))
    if cfg["mode"] not in ("planifie", "propagation", "rotation"):
        cfg["mode"] = "planifie"
    for periode in ("nuit", "jour", "rotation"):
        liste = [b for b in BANDES if b in (cfg[periode] or [])]   # toujours dans l'ordre des fréquences
        cfg[periode] = liste or list(DEFAUT[periode])
    cfg.pop("vide_min", None)               # ancien réglage en minutes, remplacé par vide_cycles
    try:
        cfg["vide_cycles"] = min(30, max(1, int(cfg["vide_cycles"])))
    except (TypeError, ValueError):
        cfg["vide_cycles"] = DEFAUT["vide_cycles"]
    try:
        cfg["max_min"] = max(4, int(cfg["max_min"]))
    except (TypeError, ValueError):
        cfg["max_min"] = DEFAUT["max_min"]
    cfg["max_min"] = max(cfg["max_min"], 2 * cfg["vide_cycles"])
    try:
        cfg["cycles"] = min(360, max(1, int(cfg["cycles"])))
    except (TypeError, ValueError):
        cfg["cycles"] = DEFAUT["cycles"]
    for k in ("manuel_n", "suivante_n"):
        try:
            cfg[k] = int(cfg[k])
        except (TypeError, ValueError):
            cfg[k] = 0
    try:
        cfg["rot_vide"] = min(359, max(0, int(cfg["rot_vide"])))
    except (TypeError, ValueError):
        cfg["rot_vide"] = DEFAUT["rot_vide"]
    cfg["pause_tx"] = cfg["pause_tx"] is True
    return cfg


MODES = {"planifie": "planifié", "propagation": "auto (propagation)", "rotation": "rotation"}


def soleil(jour):
    """Lever et coucher du soleil à la station (datetime UTC), formules de la NOAA."""
    lat, lon = STATION
    g = 2 * math.pi / 365 * (jour.timetuple().tm_yday - 1)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    phi = math.radians(lat)
    x = math.cos(math.radians(90.833)) / (math.cos(phi) * math.cos(decl)) - math.tan(phi) * math.tan(decl)
    ha = math.degrees(math.acos(max(-1.0, min(1.0, x))))
    minuit = dt.datetime(jour.year, jour.month, jour.day, tzinfo=dt.timezone.utc)
    return (minuit + dt.timedelta(minutes=720 - 4 * (lon + ha) - eqt),
            minuit + dt.timedelta(minutes=720 - 4 * (lon - ha) - eqt))


def periode_de(t_utc):
    lever, coucher = soleil(t_utc.date())
    return ("jour" if lever <= t_utc < coucher else "nuit"), lever, coucher


def decodages(bande, depuis_utc):
    """Nombre de stations décodées par WSJT-X sur la bande depuis l'instant donné (ALL_WSPR.TXT)."""
    n = 0
    try:
        with open(ALL_WSPR, encoding="utf-8", errors="replace") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 200_000))
            f.readline()
            for l in f:
                c = l.split()
                if len(c) < 6:
                    continue
                try:
                    t = dt.datetime.strptime(c[0] + c[1], "%y%m%d%H%M").replace(tzinfo=dt.timezone.utc)
                    freq = float(c[4]) * 1e6
                except ValueError:
                    continue
                if t >= depuis_utc and bande_de(freq) == bande:
                    n += 1
    except OSError:
        pass
    return n


def stations_par_bande(depuis_utc):
    """Indicatifs distincts décodés par WSJT-X depuis l'instant donné, bande par bande (ALL_WSPR.TXT)."""
    vues = {}
    try:
        with open(ALL_WSPR, encoding="utf-8", errors="replace") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 400_000))
            f.readline()
            for l in f:
                c = l.split()
                if len(c) < 6:
                    continue
                try:
                    t = dt.datetime.strptime(c[0] + c[1], "%y%m%d%H%M").replace(tzinfo=dt.timezone.utc)
                    freq = float(c[4]) * 1e6
                except ValueError:
                    continue
                ind = c[5].strip("<>")
                b = bande_de(freq)
                if t >= depuis_utc and b and ind and ind != "...":
                    vues.setdefault(b, set()).add(ind)
    except OSError:
        pass
    return vues


def _heure_ok(h):
    try:
        minutes(h)
        return True
    except (ValueError, AttributeError):
        return False


def ecrire_json(chemin, donnees):
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    tmp = chemin + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(donnees, f, ensure_ascii=False, indent=2)
    os.replace(tmp, chemin)


def creneau_actif(cfg, maintenant):
    """Renvoie (créneau en cours, date-heure de son début, prochain créneau, date-heure du prochain)."""
    cr = cfg["creneaux"]
    if not cr:
        return None, None, None, None
    m = maintenant.hour * 60 + maintenant.minute
    jour = maintenant.replace(hour=0, minute=0, second=0, microsecond=0)
    passes = [c for c in cr if minutes(c["debut"]) <= m]
    if passes:
        actif, debut = passes[-1], jour + dt.timedelta(minutes=minutes(passes[-1]["debut"]))
    else:                                   # avant le premier créneau : celui de la veille au soir
        actif = cr[-1]
        debut = jour - dt.timedelta(days=1) + dt.timedelta(minutes=minutes(cr[-1]["debut"]))
    i = cr.index(actif)
    prochain = cr[(i + 1) % len(cr)]
    t = jour + dt.timedelta(minutes=minutes(prochain["debut"]))
    if t <= maintenant:
        t += dt.timedelta(days=1)
    return actif, debut, prochain, t


def bande_de(freq):
    for nom, (_, bas, haut) in BANDES.items():
        if freq and bas <= freq <= haut:
            return nom
    return None


def rig(commande):
    """Une commande rigctld (protocole texte), renvoie la première ligne de réponse."""
    with socket.create_connection(RIGCTLD, timeout=4) as s:
        s.sendall((commande + "\n").encode())
        donnees = b""
        while not donnees.endswith(b"\n"):
            bloc = s.recv(256)
            if not bloc:
                break
            donnees += bloc
    return donnees.decode(errors="replace").strip().splitlines()[0] if donnees.strip() else ""


def lire_frequence():
    return int(float(rig("f")))


TOLERANCE_HZ = 20   # le relais du calage convertit la fréquence avec la correction : arrondi de quelques Hz


def regler_bande(bande):
    freq = BANDES[bande][0]
    r = rig(f"F {freq}")
    if r != "RPRT 0":
        raise RuntimeError(f"réglage fréquence refusé ({r})")
    r = rig("M USB 0")
    if r != "RPRT 0":
        time.sleep(1)                       # réponse vide : relais occupé ou relancé, on réessaie une fois
        r = rig("M USB 0")
        if r != "RPRT 0":
            raise RuntimeError(f"réglage du mode USB refusé ({r})")
    lue = lire_frequence()
    if lue is None or abs(lue - freq) > TOLERANCE_HZ:
        raise RuntimeError(f"le poste indique {lue} Hz au lieu de {freq} Hz")
    return freq


def fin_de_cycle(t):
    """Vrai pendant les dernières secondes d'un cycle WSPR (minute impaire, après 55 s) :
    l'émission (110,6 s) et l'enregistrement de WSJT-X sont finis, le suivant n'a pas commencé."""
    return t.minute % 2 == 1 and t.second >= 55


def premier_cycle(t):
    """Début du premier cycle WSPR entier (minute paire, seconde 00) à partir de t."""
    d = t.replace(second=0, microsecond=0)
    if d < t:
        d += dt.timedelta(minutes=1)
    if d.minute % 2:
        d += dt.timedelta(minutes=1)
    return d


def cycles_analyses(depuis, t):
    """Cycles WSPR entiers écoutés depuis l'arrivée sur la bande et déjà décodés par WSJT-X
    à l'instant t : ceux qui sont finis avant le cycle en cours (WSJT-X écrit ses décodages
    quelques secondes après la fin du cycle, donc après la fenêtre de changement de la
    seconde 55)."""
    debut_en_cours = t.replace(second=0, microsecond=0)
    if debut_en_cours.minute % 2:
        debut_en_cours -= dt.timedelta(minutes=1)
    return max(0, int((debut_en_cours - premier_cycle(depuis)).total_seconds() // 120))


def moment_changement(t):
    """Premier instant, à partir de t, où le service peut changer de bande (fin de cycle WSPR)."""
    t = t.replace(microsecond=0)
    if fin_de_cycle(t):
        return t
    if t.minute % 2 == 1:
        return t.replace(second=55)
    return (t + dt.timedelta(minutes=1)).replace(second=55)


def duree_texte(s):
    s = max(0, int(s))
    h, m, s = s // 3600, s % 3600 // 60, s % 60
    return f"{h} h {m:02d} min {s:02d} s" if h else f"{m} min {s:02d} s"


def bande_suivante(cfg, actuelle, periode):
    """Bande qui suit la bande actuelle dans la liste du mode en cours (nuit ou jour en mode auto,
    bandes cochées en rotation, toutes les bandes en mode planifié), en boucle."""
    if cfg["mode"] == "propagation":
        liste = cfg[periode]
    elif cfg["mode"] == "rotation":
        liste = cfg["rotation"]
    else:
        liste = list(BANDES)
    if actuelle in liste:
        return liste[(liste.index(actuelle) + 1) % len(liste)]
    if actuelle in BANDES:                  # hors de la liste : première bande au-dessus
        f = BANDES[actuelle][0]
        return next((b for b in liste if BANDES[b][0] > f), liste[0])
    return liste[0]


# ---------------------------------------------------------------- service

def service():
    journal = []

    def note(msg):
        ligne = f"{dt.datetime.now():%d/%m %H:%M:%S}  {msg}"
        print(msg, flush=True)
        journal.append(ligne)
        del journal[:-60]

    note("Démarrage du planificateur")
    applique = None          # clé du créneau déjà appliqué
    manuel_vu = None
    suivante_vu = None
    auto_avant = None
    freq, erreur, dernier_poll = None, None, 0
    prop = None              # mode propagation : {"periode", "bande", "depuis" (UTC), "n" décodages,
                             #                    "c" cycles entiers déjà décodés}
    rot = None               # mode rotation : {"bande", "depuis" (UTC), "n" cycles faits, "vu",
                             #                  "d" décodages, "a" cycles entiers déjà décodés}
    dernier_compte = 0
    pause_vue = None
    pause_depuis = None

    while True:
        now = dt.datetime.now()
        cfg = lire_config()
        pause = cfg["pause_tx"]

        # Pause émission (bouton) : plus de changement automatique de bande.
        if pause != pause_vue:
            if pause:
                pause_depuis = now
                note("Pause émission : la station radio émet, station WSPR en pause")
            elif pause_vue is not None:
                utc = dt.datetime.now(dt.timezone.utc)
                # les cycles de la pause ne comptent pas : décomptes repris à zéro sur la bande
                if prop and prop["depuis"]:
                    prop.update(depuis=utc, n=0, c=0)
                if rot and rot["depuis"]:
                    rot.update(depuis=utc, d=0, a=0)
                note("Fin de la pause émission : reprise de la station WSPR")
            pause_vue = pause
        actif, debut, prochain, t_prochain = creneau_actif(cfg, now)
        cle = f"{debut:%Y-%m-%d %H:%M} {actif['bande']}" if actif else None

        if (cfg["auto"], cfg["mode"]) != auto_avant:
            if auto_avant is not None:
                if cfg["auto"] != auto_avant[0]:
                    note("Changement automatique " + ("repris" if cfg["auto"] else "mis en pause"))
                if cfg["mode"] != auto_avant[1]:
                    note("Mode " + MODES[cfg["mode"]])
            applique, prop, rot, auto_avant = None, None, None, (cfg["auto"], cfg["mode"])

        # Passage manuel demandé par la fenêtre : appliqué tout de suite.
        if cfg["manuel_n"] != manuel_vu:
            if manuel_vu is not None and cfg["manuel"] in BANDES:
                try:
                    freq = regler_bande(cfg["manuel"])
                    note(f"Passage manuel sur {cfg['manuel']} ({freq / 1000:.1f} kHz)")
                    erreur = None
                except Exception as e:  # noqa: BLE001
                    erreur = f"passage manuel sur {cfg['manuel']} : {e}"
                    note("Échec du " + erreur)
            manuel_vu = cfg["manuel_n"]

        # Bouton « Suivante » : bande suivante tout de suite, l'automatique continue depuis elle.
        if cfg["suivante_n"] != suivante_vu:
            if suivante_vu is not None:
                try:
                    actuelle = bande_de(lire_frequence())
                    b = bande_suivante(cfg, actuelle, periode_de(dt.datetime.now(dt.timezone.utc))[0])
                    freq = regler_bande(b)
                    note(f"Bande suivante : {actuelle or 'hors bande'} → {b} ({freq / 1000:.1f} kHz)")
                    erreur = None
                except Exception as e:  # noqa: BLE001
                    erreur = f"passage sur la bande suivante : {e}"
                    note("Échec du " + erreur)
            suivante_vu = cfg["suivante_n"]

        if time.monotonic() - dernier_poll > 5:
            dernier_poll = time.monotonic()
            try:
                freq = lire_frequence()
                if erreur and erreur.startswith("rigctld"):
                    erreur = None
            except Exception as e:  # noqa: BLE001
                if not (erreur or "").startswith("rigctld"):
                    note(f"rigctld injoignable : {e}")
                freq, erreur = None, f"rigctld injoignable : {e}"

        attente = None
        maintenant_utc = dt.datetime.now(dt.timezone.utc)
        periode, lever, coucher = periode_de(maintenant_utc)
        if cfg["auto"] and cfg["mode"] == "propagation" and freq is not None and not pause:
            liste = cfg[periode]
            actuelle = bande_de(freq)
            if prop is None or prop["periode"] != periode or prop["bande"] not in liste:
                # début du mode, passage jour/nuit ou liste modifiée
                b = actuelle if actuelle in liste else liste[0]
                prop = {"periode": periode, "bande": b, "depuis": None, "n": 0, "c": 0}
                note(f"Mode auto, {periode} : bandes {' '.join(liste)}, départ sur {b}")
            elif prop["depuis"] and actuelle and actuelle != prop["bande"]:
                # bande changée à la main (poste ATS Mini, WSJT-X) : on la suit
                prop.update(bande=actuelle, depuis=maintenant_utc, n=0, c=0)
                note(f"Bande changée à la main : {actuelle}, suivie par le mode auto")

            if prop["depuis"] is None:
                if actuelle == prop["bande"]:
                    prop["depuis"] = maintenant_utc
                elif fin_de_cycle(now):
                    try:
                        regler_bande(prop["bande"])
                        freq = BANDES[prop["bande"]][0]
                        prop["depuis"] = maintenant_utc
                        note(f"Mode auto : passage sur {prop['bande']} ({freq / 1000:.1f} kHz)")
                        erreur = None
                    except Exception as e:  # noqa: BLE001
                        erreur = f"passage sur {prop['bande']} : {e}"
                        note("Échec du " + erreur + " (nouvel essai au prochain cycle)")
                        time.sleep(5)
                else:
                    attente = prop["bande"]
            else:
                if time.monotonic() - dernier_compte > 30 or fin_de_cycle(now):
                    dernier_compte = time.monotonic()
                    # décodages des cycles entiers seulement (un cycle entamé avant l'arrivée ne compte pas)
                    prop["n"] = decodages(prop["bande"], premier_cycle(prop["depuis"]))
                prop["c"] = cycles_analyses(prop["depuis"], maintenant_utc)
                duree = (maintenant_utc - prop["depuis"]).total_seconds() / 60
                if fin_de_cycle(now) and (duree >= cfg["max_min"]
                                          or (prop["c"] >= cfg["vide_cycles"] and prop["n"] == 0)):
                    suivante = liste[(liste.index(prop["bande"]) + 1) % len(liste)]
                    raison = (f"rien décodé en {prop['c']} cycle{'s' if prop['c'] > 1 else ''}" if prop["n"] == 0
                              else f"{prop['n']} décodages en {cfg['max_min']} min")
                    if suivante == prop["bande"]:
                        prop.update(depuis=maintenant_utc, n=0, c=0)
                    else:
                        try:
                            regler_bande(suivante)
                            freq = BANDES[suivante][0]
                            note(f"{prop['bande']} : {raison} → {suivante} ({freq / 1000:.1f} kHz)")
                            prop.update(bande=suivante, depuis=maintenant_utc, n=0, c=0)
                            erreur = None
                        except Exception as e:  # noqa: BLE001
                            erreur = f"passage sur {suivante} : {e}"
                            note("Échec du " + erreur + " (nouvel essai au prochain cycle)")
                            time.sleep(5)

        if cfg["auto"] and cfg["mode"] == "rotation" and freq is not None and not pause:
            liste = cfg["rotation"]
            actuelle = bande_de(freq)
            if rot is None or rot["bande"] not in liste:
                # début du mode ou liste modifiée
                b = actuelle if actuelle in liste else liste[0]
                rot = {"bande": b, "depuis": None, "n": 0, "vu": None, "d": 0, "a": 0}
                note(f"Mode rotation : bandes {' '.join(liste)}, {cfg['cycles']} cycles par bande, départ sur {b}")
            elif rot["depuis"] and actuelle and actuelle != rot["bande"]:
                # bande changée à la main (poste ATS Mini, WSJT-X) : on la suit
                rot.update(bande=actuelle, depuis=maintenant_utc, n=0, d=0, a=0)
                note(f"Bande changée à la main : {actuelle}, suivie par la rotation")

            if rot["depuis"] is None:
                if actuelle == rot["bande"]:
                    rot["depuis"] = maintenant_utc
                elif fin_de_cycle(now):
                    try:
                        regler_bande(rot["bande"])
                        freq = BANDES[rot["bande"]][0]
                        rot["depuis"] = maintenant_utc
                        note(f"Mode rotation : passage sur {rot['bande']} ({freq / 1000:.1f} kHz)")
                        erreur = None
                    except Exception as e:  # noqa: BLE001
                        erreur = f"passage sur {rot['bande']} : {e}"
                        note("Échec du " + erreur + " (nouvel essai au prochain cycle)")
                        time.sleep(5)
                else:
                    attente = rot["bande"]
            else:
                if time.monotonic() - dernier_compte > 30 or fin_de_cycle(now):
                    dernier_compte = time.monotonic()
                    rot["d"] = decodages(rot["bande"], premier_cycle(rot["depuis"]))
                rot["a"] = cycles_analyses(rot["depuis"], maintenant_utc)
                if (fin_de_cycle(now) and rot["vu"] != f"{now:%H:%M}"
                        and (maintenant_utc - rot["depuis"]).total_seconds() > 60):
                    # un cycle WSPR de plus sur la bande (compté une fois, en fin de cycle)
                    rot["vu"] = f"{now:%H:%M}"
                    rot["n"] += 1
                    muette = (0 < cfg["rot_vide"] < cfg["cycles"] and rot["a"] >= cfg["rot_vide"]
                              and rot["d"] == 0)
                    if rot["n"] >= cfg["cycles"] or muette:
                        suivante = liste[(liste.index(rot["bande"]) + 1) % len(liste)]
                        raison = (f"rien décodé en {rot['a']} cycle{'s' if rot['a'] > 1 else ''}"
                                  if muette and rot["n"] < cfg["cycles"] else f"{rot['n']} cycles faits")
                        if suivante == rot["bande"]:
                            rot["n"] = 0
                        else:
                            try:
                                regler_bande(suivante)
                                freq = BANDES[suivante][0]
                                note(f"{rot['bande']} : {raison} → {suivante} ({freq / 1000:.1f} kHz)")
                                rot.update(bande=suivante, depuis=maintenant_utc, n=0, d=0, a=0)
                                erreur = None
                            except Exception as e:  # noqa: BLE001
                                erreur = f"passage sur {suivante} : {e}"
                                note("Échec du " + erreur + " (nouvel essai au prochain cycle)")
                                rot["n"] -= 1
                                time.sleep(5)

        if (cfg["auto"] and cfg["mode"] == "planifie" and actif and cle != applique and freq is not None
                and not pause):
            voulu = BANDES[actif["bande"]][0]
            if abs(freq - voulu) <= TOLERANCE_HZ:
                applique = cle                       # déjà sur la bonne fréquence
            elif fin_de_cycle(now):
                try:
                    regler_bande(actif["bande"])
                    freq = voulu
                    note(f"Créneau {actif['debut']} : passage sur {actif['bande']} ({voulu / 1000:.1f} kHz)")
                    applique, erreur = cle, None
                except Exception as e:  # noqa: BLE001
                    erreur = f"passage sur {actif['bande']} : {e}"
                    note("Échec du " + erreur + " (nouvel essai au prochain cycle)")
                    time.sleep(5)                    # sortir de la fenêtre avant de réessayer
            else:
                attente = actif["bande"]

        ecrire_json(ETAT, {
            "maj": now.isoformat(timespec="seconds"),
            "freq": freq,
            "bande": bande_de(freq),
            "auto": cfg["auto"],
            "mode": cfg["mode"],
            "periode": periode,
            "lever": lever.isoformat(timespec="minutes"),
            "coucher": coucher.isoformat(timespec="minutes"),
            "prop": dict(prop, depuis=prop["depuis"].isoformat(timespec="seconds") if prop["depuis"] else None,
                         vide_cycles=cfg["vide_cycles"], max_min=cfg["max_min"]) if prop else None,
            "rot": dict(rot, depuis=rot["depuis"].isoformat(timespec="seconds") if rot["depuis"] else None,
                        cycles=cfg["cycles"], rot_vide=cfg["rot_vide"]) if rot else None,
            "creneau": actif,
            "prochain": dict(prochain, quand=t_prochain.isoformat(timespec="minutes")) if prochain else None,
            "attente": attente,
            "erreur": erreur,
            "pause_tx": pause_depuis.isoformat(timespec="seconds") if pause else None,
            "journal": journal,
        })
        time.sleep(1)


def decompte(e):
    """Texte « Changement de bande dans … → bande » d'après l'état du service."""
    if not e.get("auto") or e.get("attente") or e.get("pause_tx"):
        return ""
    now = dt.datetime.now().astimezone()
    suffixe = ""
    if e.get("mode") == "propagation":
        pr = e.get("prop")
        if not (pr and pr.get("depuis")):
            return ""
        cfg = lire_config()
        periode = e.get("periode", "nuit")
        liste = cfg[periode]
        depuis = dt.datetime.fromisoformat(pr["depuis"]).astimezone()
        if pr["n"]:
            cible = depuis + dt.timedelta(minutes=pr["max_min"])
        else:
            # N cycles entiers décodés : changement à la fin du cycle suivant
            cible = max(now, premier_cycle(depuis) + dt.timedelta(minutes=2 * pr["vide_cycles"], seconds=115))
            suffixe = " si toujours rien"
        vers = liste[(liste.index(pr["bande"]) + 1) % len(liste)] if pr["bande"] in liste else liste[0]
        # passage jour / nuit avant l'échéance ?
        lever = dt.datetime.fromisoformat(e["lever"]).astimezone()
        coucher = dt.datetime.fromisoformat(e["coucher"]).astimezone()
        if periode == "jour":
            bascule, autre, quoi = coucher, cfg["nuit"], "coucher du soleil"
        else:
            bascule = lever if lever > now else lever + dt.timedelta(days=1)
            autre, quoi = cfg["jour"], "lever du soleil"
        if bascule < cible:
            cible = bascule
            vers = pr["bande"] if pr["bande"] in autre else autre[0]
            suffixe = f" ({quoi})"
        if vers == pr["bande"]:
            return ""
    elif e.get("mode") == "rotation":
        r = e.get("rot")
        if not (r and r.get("depuis")):
            return ""
        liste = lire_config()["rotation"]
        vers = liste[(liste.index(r["bande"]) + 1) % len(liste)] if r["bande"] in liste else liste[0]
        if vers == r["bande"]:
            return ""
        depuis = dt.datetime.fromisoformat(r["depuis"]).astimezone()
        # premier fin de cycle compté : plus d'une minute après l'arrivée sur la bande
        prochaine = moment_changement(max(now, depuis + dt.timedelta(seconds=61)))
        cible = prochaine + dt.timedelta(minutes=2 * (max(1, r["cycles"] - r["n"]) - 1))
        x = r.get("rot_vide", 0)
        if 0 < x < r["cycles"] and not r.get("d"):
            # bande muette : quittée à la fin du cycle qui suit les X cycles entiers sans décodage
            muette = max(now, premier_cycle(depuis) + dt.timedelta(minutes=2 * x, seconds=115))
            if muette < cible:
                cible, suffixe = muette, " si toujours rien"
    else:
        p = e.get("prochain")
        if not p:
            return ""
        cible, vers = dt.datetime.fromisoformat(p["quand"]).astimezone(), p["bande"]
    quand = moment_changement(cible)
    return (f"Changement de bande dans {duree_texte((quand - now).total_seconds())} → {vers}"
            f"{suffixe}   (à {quand:%H:%M:%S})")


# ---------------------------------------------------------------- API réseau (appli tablette)

PORT_API = 8078
CLES_REGLAGES = {          # réglages modifiables par l'API : clé → type attendu
    "auto": bool, "mode": str, "nuit": list, "jour": list, "rotation": list,
    "vide_cycles": int, "max_min": int, "cycles": int, "rot_vide": int, "pause_tx": bool,
}


def lire_etat():
    """État écrit par le service, avec « vieux » = vrai si le service ne tourne plus."""
    try:
        with open(ETAT, encoding="utf-8") as f:
            e = json.load(f)
        vieux = (dt.datetime.now() - dt.datetime.fromisoformat(e["maj"])).total_seconds() > 10
    except (OSError, ValueError, KeyError):
        e, vieux = {}, True
    e["vieux"] = vieux
    return e


def resume():
    """Tout ce qu'affiche la fenêtre, en un seul objet JSON."""
    e = lire_etat()
    cfg = lire_config()
    vues = stations_par_bande(dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1))
    services = {}
    for nom in SERVICES:
        r = subprocess.run(["systemctl", "is-active", nom], capture_output=True, text=True)
        services[nom] = r.stdout.strip() == "active"
    return {
        "etat": e,
        "decompte": "" if e["vieux"] else decompte(e),
        "reglages": {k: cfg[k] for k in CLES_REGLAGES},
        "creneaux": cfg["creneaux"],
        "bandes": list(BANDES),
        "stations": {b: len(vues[b]) for b in BANDES if b in vues},
        "stations_total": len(set().union(*vues.values())) if vues else 0,
        "services": services,
        "avertissement": AVERTISSEMENT if cfg["pause_tx"] else None,
    }


def api(port=PORT_API):
    """Petit serveur HTTP pour l'appli tablette :
        GET  /etat                       état, décompte, réglages, stations reçues, services
        GET  /trafic?depuis=N            supervision du CAT (logiciels connectés, commandes, réponses)
        POST /manuel   {"bande": "20m"}  passage immédiat (met l'automatique en pause)
        POST /suivante                   bande suivante de la liste du mode (l'automatique continue)
        POST /reglages {"mode": "rotation", "auto": true, …}  réglages du planificateur
                       {"pause_tx": true}  pause émission (« avertissement » fr, en, it, es dans /etat)
    Le service « bandes-wspr » fait le travail : l'API ne fait que lire et écrire ses fichiers."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Requete(BaseHTTPRequestHandler):
        def repondre(self, code, donnees):
            corps = json.dumps(donnees, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(corps)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(corps)

        def do_GET(self):  # noqa: N802
            if self.path.split("?")[0] in ("/etat", "/"):
                self.repondre(200, resume())
            elif self.path.split("?")[0] == "/trafic":
                # supervision du CAT : relayée depuis calage-ats (127.0.0.1:8079, local seulement)
                requete = self.path.split("?", 1)[1] if "?" in self.path else ""
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:8079/etat?{requete}", timeout=3) as r:
                        self.repondre(200, json.load(r))
                except (OSError, ValueError) as ex:
                    self.repondre(503, {"erreur": f"calage-ats injoignable : {ex}"})
            else:
                self.repondre(404, {"erreur": "inconnu"})

        def do_POST(self):  # noqa: N802
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 10_000:
                    raise ValueError("requête trop longue")
                d = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(d, dict):
                    raise ValueError("objet JSON attendu")
            except ValueError as ex:
                self.repondre(400, {"erreur": str(ex)})
                return
            cfg = lire_config()
            if self.path == "/manuel":
                if d.get("bande") not in BANDES:
                    self.repondre(400, {"erreur": "bande inconnue"})
                    return
                cfg.update(auto=False, manuel=d["bande"], manuel_n=cfg["manuel_n"] + 1)
            elif self.path == "/suivante":
                cfg["suivante_n"] += 1
            elif self.path == "/reglages":
                for k, v in d.items():
                    t = CLES_REGLAGES.get(k)
                    if t is None or not isinstance(v, t) or (t is int and isinstance(v, bool)):
                        self.repondre(400, {"erreur": f"réglage refusé : {k}"})
                        return
                    if t is list and not all(b in BANDES for b in v):
                        self.repondre(400, {"erreur": f"bande inconnue dans {k}"})
                        return
                    cfg[k] = v
            else:
                self.repondre(404, {"erreur": "inconnu"})
                return
            ecrire_json(CONFIG, cfg)
            ecrire_json(CONFIG, lire_config())          # réglages ramenés dans leurs limites
            self.repondre(200, resume())

        def log_message(self, *args):
            pass

    print(f"API Bandes WSPR sur le port {port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Requete).serve_forever()


# ---------------------------------------------------------------- fenêtre

def fenetre():
    import tkinter as tk
    from tkinter import messagebox, ttk

    racine = tk.Tk(className="bandes-wspr")
    racine.title("Bandes WSPR — ATS Mini")
    try:                                    # icône de la fenêtre (dock, barre des tâches)
        racine.iconphoto(True, tk.PhotoImage(file=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                               "icones", "bandes-wspr.png")))
    except tk.TclError:
        pass
    racine.minsize(660, 600)
    style = ttk.Style()
    style.configure("Grand.TLabel", font=("TkDefaultFont", 20, "bold"))
    style.configure("Titre.TLabel", font=("TkDefaultFont", 10, "bold"))

    principal = ttk.Frame(racine, padding=12)
    principal.pack(fill="both", expand=True)

    # --- bandeau d'avertissement pendant la pause émission (cadre uniforme, caché le reste du temps)
    bandeau = tk.Frame(principal, bg="#fdecea", highlightthickness=2, highlightbackground="#c0392b",
                       highlightcolor="#c0392b", padx=10, pady=8)
    tk.Label(bandeau, text="⚠  ÉMISSION EN COURS — TRANSMITTING — IN TRASMISSIONE — TRANSMITIENDO",
             bg="#fdecea", fg="#a93226", font=("TkDefaultFont", 12, "bold")).pack(anchor="w")
    for langue in ("fr", "en", "it", "es"):
        tk.Label(bandeau, text=AVERTISSEMENT[langue], bg="#fdecea", fg="#5b1a14", justify="left",
                 wraplength=600, font=("TkDefaultFont", 10, "bold" if langue == "fr" else "normal")
                 ).pack(anchor="w", pady=(3, 0))

    # --- état
    cadre_etat = ttk.LabelFrame(principal, text="Poste", padding=10)
    cadre_etat.pack(fill="x")

    def montrer_pause(en_pause):
        btn_pause.config(text="▶ Reprendre le WSPR" if en_pause else "⏸ Pause émission")
        if en_pause and not bandeau.winfo_ismapped():
            bandeau.pack(fill="x", pady=(0, 8), before=cadre_etat)
        elif not en_pause and bandeau.winfo_ismapped():
            bandeau.pack_forget()
    ligne_bande = ttk.Frame(cadre_etat)
    ligne_bande.pack(fill="x")
    lbl_bande = ttk.Label(ligne_bande, text="…", style="Grand.TLabel")
    lbl_bande.pack(side="left")

    def suivante():
        cfg = lire_config()
        cfg["suivante_n"] += 1
        ecrire_json(CONFIG, cfg)

    style.configure("Suivante.TButton", font=("TkDefaultFont", 12, "bold"), padding=(10, 4))
    ttk.Button(ligne_bande, text="Suivante →", style="Suivante.TButton", command=suivante).pack(side="left", padx=(16, 0))

    def basculer_pause():
        cfg = lire_config()
        cfg["pause_tx"] = not cfg["pause_tx"]
        ecrire_json(CONFIG, cfg)
        montrer_pause(cfg["pause_tx"])

    btn_pause = ttk.Button(ligne_bande, style="Suivante.TButton", command=basculer_pause)
    btn_pause.pack(side="left", padx=(10, 0))
    lbl_creneau = ttk.Label(cadre_etat, text="")
    lbl_creneau.pack(anchor="w", pady=(4, 0))
    lbl_stations = ttk.Label(cadre_etat, text="", font=("TkDefaultFont", 14, "bold"), wraplength=620)
    lbl_stations.pack(anchor="w", pady=(4, 0))
    lbl_decompte = ttk.Label(cadre_etat, text="", font=("TkDefaultFont", 13, "bold"), foreground="#0076a5")
    lbl_decompte.pack(anchor="w", pady=(4, 0))
    lbl_attente = ttk.Label(cadre_etat, text="")
    lbl_attente.pack(anchor="w")
    lbl_erreur = ttk.Label(cadre_etat, text="", foreground="#c0392b", wraplength=520)
    lbl_erreur.pack(anchor="w")
    ligne_srv = ttk.Frame(cadre_etat)
    ligne_srv.pack(anchor="w", pady=(6, 0))
    voyants = {}
    for nom in SERVICES:
        c = tk.Canvas(ligne_srv, width=14, height=14, highlightthickness=0)
        c.pack(side="left")
        rond = c.create_oval(2, 2, 12, 12, fill="#888888", outline="")
        ttk.Label(ligne_srv, text=nom).pack(side="left", padx=(4, 14))
        voyants[nom] = (c, rond)

    # --- correction de fréquence (service calage-ats)
    cadre_cal = ttk.LabelFrame(principal, text="Correction de fréquence d'après WSPR", padding=10)
    cadre_cal.pack(fill="x", pady=(8, 0))
    lbl_cal = ttk.Label(cadre_cal, text="…", style="Titre.TLabel")
    lbl_cal.pack(anchor="w")
    lbl_mes = ttk.Label(cadre_cal, text="", wraplength=520)
    lbl_mes.pack(anchor="w")
    ligne_cal = ttk.Frame(cadre_cal)
    ligne_cal.pack(anchor="w", pady=(4, 0))
    var_cal = tk.BooleanVar(value=True)

    def lire_calage():
        try:
            with open(CALAGE, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def maj_calage(**champs):
        c = lire_calage()
        if c is not None:
            c.update(champs)
            ecrire_json(CALAGE, c)

    ttk.Checkbutton(ligne_cal, text="Mise à jour automatique (toutes les 10 min)", variable=var_cal,
                    command=lambda: maj_calage(auto=var_cal.get())).pack(side="left")

    def raz():
        if messagebox.askyesno("Bandes WSPR", "Remettre la correction de fréquence à zéro ?\n"
                               "Elle sera remesurée d'après les prochains spots si la mise à jour automatique est active."):
            maj_calage(raz=dt.datetime.now().isoformat(timespec="seconds"))

    ttk.Button(ligne_cal, text="Remettre à zéro", command=raz).pack(side="left", padx=10)

    def afficher_calage():
        c = lire_calage()
        if c is None:
            lbl_cal.config(text="Service calage-ats non installé")
            return
        ppm = c.get("ppm", 0.0)
        morceaux = []
        for nom, info in sorted((c.get("bandes") or {}).items(), key=lambda kv: BANDES[kv[0]][0] if kv[0] in BANDES else 0):
            hz = info["ppm"] * BANDES[nom][0] / 1e6 if nom in BANDES else 0
            morceaux.append(f"{nom} {hz:+.0f} Hz")
        lbl_cal.config(text="Erreur corrigée : " + ("  ·  ".join(morceaux) if morceaux else "aucune bande mesurée")
                            + f"   (autres bandes : {ppm:+.2f} ppm)")
        m = c.get("mesure") or {}
        if m.get("quand"):
            quand = dt.datetime.fromisoformat(m["quand"]).astimezone().strftime("%H:%M")
            det = m.get("bandes") or {}
            if det:
                txt = f"Dernière mesure à {quand}, écart restant : " + "  ·  ".join(
                    f"{b} {d['ecart_hz']:+.1f} Hz ({d['spots']} spots)" for b, d in sorted(det.items()))
            elif m.get("ecart_hz") is None:
                txt = f"Dernière mesure à {quand} : pas assez de spots comparables."
            else:
                txt = f"Dernière mesure à {quand} : écart restant {m['ecart_hz']:+.1f} Hz sur {m['spots']} spots."
            lbl_mes.config(text=txt + "  (comparaison avec les autres stations sur wspr.live)")
        if var_cal.get() != c.get("auto", True):
            var_cal.set(c.get("auto", True))

    var_auto = tk.BooleanVar(value=lire_config()["auto"])

    def basculer_auto():
        cfg = lire_config()
        cfg["auto"] = var_auto.get()
        ecrire_json(CONFIG, cfg)

    ligne_auto = ttk.Frame(principal)
    ligne_auto.pack(anchor="w", pady=(10, 0))
    ttk.Checkbutton(ligne_auto, text="Changement automatique :",
                    variable=var_auto, command=basculer_auto).pack(side="left")
    var_mode = tk.StringVar(value=lire_config()["mode"])

    def changer_mode():
        cfg = lire_config()
        cfg["mode"] = var_mode.get()
        ecrire_json(CONFIG, cfg)
        montrer_mode()

    ttk.Radiobutton(ligne_auto, text="mode planifié", value="planifie", variable=var_mode,
                    command=changer_mode).pack(side="left", padx=(10, 0))
    ttk.Radiobutton(ligne_auto, text="mode auto (propagation)", value="propagation", variable=var_mode,
                    command=changer_mode).pack(side="left", padx=(10, 0))
    ttk.Radiobutton(ligne_auto, text="mode rotation", value="rotation", variable=var_mode,
                    command=changer_mode).pack(side="left", padx=(10, 0))

    # --- passage manuel
    cadre_man = ttk.LabelFrame(principal, text="Passer maintenant sur (met l'automatique en pause)", padding=8)
    cadre_man.pack(fill="x", pady=(8, 0))

    def manuel(bande):
        cfg = lire_config()
        cfg.update(auto=False, manuel=bande, manuel_n=cfg["manuel_n"] + 1)
        var_auto.set(False)
        ecrire_json(CONFIG, cfg)

    for i, b in enumerate(BANDES):
        ttk.Button(cadre_man, text=b, width=6, command=lambda b=b: manuel(b)).grid(
            row=i // 5, column=i % 5, padx=3, pady=3)

    # --- mode auto (propagation)
    zone_mode = ttk.Frame(principal)
    zone_mode.pack(fill="x")
    cadre_prop = ttk.LabelFrame(zone_mode, text="Mode auto : bandes selon le jour et la nuit", padding=8)
    lbl_soleil = ttk.Label(cadre_prop, text="")
    lbl_soleil.grid(row=0, column=0, columnspan=len(BANDES) + 1, sticky="w")
    vars_bandes = {}
    en_synchro = [False]        # vrai pendant que la fenêtre se recale sur la config : rien à réécrire

    def enregistrer_bandes():
        cfg = lire_config()
        for p in ("nuit", "jour"):
            choix = [b for b in BANDES if vars_bandes[p][b].get()]
            if not choix:
                messagebox.showerror("Bandes WSPR", f"Il faut au moins une bande pour la {p}.")
                vars_bandes[p][cfg[p][0]].set(True)
                return
            cfg[p] = choix
        ecrire_json(CONFIG, cfg)

    cfg0 = lire_config()
    for r, p in enumerate(("nuit", "jour"), start=1):
        ttk.Label(cadre_prop, text=p.capitalize(), width=6).grid(row=r, column=0, sticky="w", pady=2)
        vars_bandes[p] = {}
        for i, b in enumerate(BANDES):
            v = tk.BooleanVar(value=b in cfg0[p])
            vars_bandes[p][b] = v
            ttk.Checkbutton(cadre_prop, text=b, variable=v, command=enregistrer_bandes).grid(
                row=r, column=i + 1, sticky="w", padx=1)
    ligne_durees = ttk.Frame(cadre_prop)
    ligne_durees.grid(row=3, column=0, columnspan=len(BANDES) + 1, sticky="w", pady=(6, 0))
    var_vide = tk.StringVar(value=str(cfg0["vide_cycles"]))
    var_max = tk.StringVar(value=str(cfg0["max_min"]))

    def enregistrer_durees(*_):
        try:
            vide, mx = int(var_vide.get()), int(var_max.get())
        except ValueError:
            return
        cfg = lire_config()
        if not 1 <= vide <= 30:
            return
        cfg["vide_cycles"], cfg["max_min"] = vide, mx
        if not en_synchro[0]:
            ecrire_json(CONFIG, cfg)

    ttk.Label(ligne_durees, text="Bande suivante après").pack(side="left")
    ttk.Spinbox(ligne_durees, from_=1, to=30, increment=1, width=4, textvariable=var_vide,
                command=enregistrer_durees).pack(side="left", padx=4)
    ttk.Label(ligne_durees, text="cycles WSPR (2 min) sans décodage, sinon après").pack(side="left")
    ttk.Spinbox(ligne_durees, from_=10, to=240, increment=5, width=4, textvariable=var_max,
                command=enregistrer_durees).pack(side="left", padx=4)
    ttk.Label(ligne_durees, text="min").pack(side="left")
    var_vide.trace_add("write", enregistrer_durees)
    var_max.trace_add("write", enregistrer_durees)

    # --- mode rotation
    cadre_rot = ttk.LabelFrame(zone_mode, text="Mode rotation : bandes parcourues tour à tour", padding=8)
    vars_rot = {}

    def enregistrer_rotation():
        cfg = lire_config()
        choix = [b for b in BANDES if vars_rot[b].get()]
        if not choix:
            messagebox.showerror("Bandes WSPR", "Il faut au moins une bande pour la rotation.")
            vars_rot[cfg["rotation"][0]].set(True)
            return
        cfg["rotation"] = choix
        ecrire_json(CONFIG, cfg)

    for i, b in enumerate(BANDES):
        v = tk.BooleanVar(value=b in cfg0["rotation"])
        vars_rot[b] = v
        ttk.Checkbutton(cadre_rot, text=b, variable=v, command=enregistrer_rotation).grid(
            row=0, column=i, sticky="w", padx=1)
    ligne_cycles = ttk.Frame(cadre_rot)
    ligne_cycles.grid(row=1, column=0, columnspan=len(BANDES), sticky="w", pady=(6, 0))
    var_cycles = tk.StringVar(value=str(cfg0["cycles"]))
    lbl_cycles = ttk.Label(ligne_cycles, text="")

    def enregistrer_cycles(*_):
        try:
            n = int(var_cycles.get())
        except ValueError:
            return
        if not 1 <= n <= 360:
            return
        lbl_cycles.config(text=f"cycles WSPR (soit {duree_texte(n * 120).replace(' 00 s', '')} par bande)")
        cfg = lire_config()
        cfg["cycles"] = n
        if not en_synchro[0]:
            ecrire_json(CONFIG, cfg)

    ttk.Label(ligne_cycles, text="Bande suivante après").pack(side="left")
    ttk.Spinbox(ligne_cycles, from_=1, to=360, increment=1, width=4, textvariable=var_cycles,
                command=enregistrer_cycles).pack(side="left", padx=4)
    lbl_cycles.pack(side="left")
    var_cycles.trace_add("write", enregistrer_cycles)
    ligne_muette = ttk.Frame(cadre_rot)
    ligne_muette.grid(row=2, column=0, columnspan=len(BANDES), sticky="w", pady=(4, 0))
    var_rot_vide = tk.StringVar(value=str(cfg0["rot_vide"]))
    lbl_muette = ttk.Label(ligne_muette, text="")

    def enregistrer_rot_vide(*_):
        try:
            x = int(var_rot_vide.get())
        except ValueError:
            return
        cfg = lire_config()
        if not 0 <= x <= 359:
            return
        try:
            n = int(var_cycles.get())           # valeur de la case, peut-être pas encore enregistrée
        except ValueError:
            n = cfg["cycles"]
        if x == 0:
            info = "(0 = jamais)"
        elif x >= n:
            info = f"(sans effet : doit être inférieur aux {n} cycles ci-dessus)"
        else:
            info = "(cycles entiers, changement à la fin du cycle suivant ; 0 = jamais)"
        lbl_muette.config(text=f"cycles WSPR sans aucun décodage  {info}")
        cfg["rot_vide"] = x
        if not en_synchro[0]:
            ecrire_json(CONFIG, cfg)

    ttk.Label(ligne_muette, text="Bande muette : suivante dès").pack(side="left")
    ttk.Spinbox(ligne_muette, from_=0, to=359, increment=1, width=4, textvariable=var_rot_vide,
                command=enregistrer_rot_vide).pack(side="left", padx=4)
    lbl_muette.pack(side="left")
    var_rot_vide.trace_add("write", enregistrer_rot_vide)
    var_cycles.trace_add("write", enregistrer_rot_vide)
    enregistrer_cycles()
    enregistrer_rot_vide()
    ttk.Label(cadre_rot, text="Les bandes cochées sont parcourues dans l'ordre, de la plus basse à la plus haute, "
                              "le changement se faisant en fin de cycle WSPR.").grid(
        row=3, column=0, columnspan=len(BANDES), sticky="w", pady=(4, 0))

    # --- planning
    cadre_plan = ttk.LabelFrame(zone_mode, text="Planning (heure locale)", padding=8)

    def montrer_mode():
        cadres = {"propagation": cadre_prop, "rotation": cadre_rot, "planifie": cadre_plan}
        for cadre in cadres.values():
            cadre.pack_forget()
        cadres.get(var_mode.get(), cadre_plan).pack(fill="x", pady=(8, 0))
    lignes_cadre = ttk.Frame(cadre_plan)
    lignes_cadre.pack(fill="x")
    lignes = []
    lbl_modif = ttk.Label(cadre_plan, text="")

    def marquer(*_):
        lbl_modif.config(text="Modifications non enregistrées")

    def ajouter_ligne(debut="12:00", bande="20m"):
        f = ttk.Frame(lignes_cadre)
        f.pack(fill="x", pady=2)
        ttk.Label(f, text="À partir de").pack(side="left")
        v_h = tk.StringVar(value=debut)
        ttk.Entry(f, textvariable=v_h, width=6, justify="center").pack(side="left", padx=6)
        ttk.Label(f, text="→").pack(side="left")
        v_b = tk.StringVar(value=bande)
        ttk.Combobox(f, textvariable=v_b, values=list(BANDES), width=6, state="readonly").pack(side="left", padx=6)
        ligne = {"cadre": f, "h": v_h, "b": v_b}

        def supprimer():
            f.destroy()
            lignes.remove(ligne)
            marquer()

        ttk.Button(f, text="Supprimer", command=supprimer).pack(side="left", padx=6)
        v_h.trace_add("write", marquer)
        v_b.trace_add("write", marquer)
        lignes.append(ligne)

    def remplir(creneaux):
        for l in list(lignes):
            l["cadre"].destroy()
        lignes.clear()
        for c in creneaux:
            ajouter_ligne(c["debut"], c["bande"])
        lbl_modif.config(text="")

    def enregistrer():
        creneaux, vues = [], set()
        for l in lignes:
            h = l["h"].get().strip().replace("h", ":").replace("H", ":")
            if ":" not in h:
                h += ":00"
            try:
                m = minutes(h)
            except ValueError:
                messagebox.showerror("Bandes WSPR", f"Heure invalide : « {l['h'].get()} » (format HH:MM)")
                return
            if m in vues:
                messagebox.showerror("Bandes WSPR", f"Deux créneaux commencent à {h}.")
                return
            vues.add(m)
            creneaux.append({"debut": f"{m // 60:02d}:{m % 60:02d}", "bande": l["b"].get()})
        if not creneaux:
            messagebox.showerror("Bandes WSPR", "Il faut au moins un créneau.")
            return
        creneaux.sort(key=lambda c: minutes(c["debut"]))
        cfg = lire_config()
        cfg["creneaux"] = creneaux
        ecrire_json(CONFIG, cfg)
        remplir(creneaux)
        lbl_modif.config(text="Planning enregistré")

    boutons = ttk.Frame(cadre_plan)
    boutons.pack(fill="x", pady=(6, 0))
    ttk.Button(boutons, text="Ajouter un créneau", command=lambda: (ajouter_ligne(), marquer())).pack(side="left")
    ttk.Button(boutons, text="Enregistrer", command=enregistrer).pack(side="left", padx=6)
    ttk.Button(boutons, text="Annuler les modifications",
               command=lambda: remplir(lire_config()["creneaux"])).pack(side="left")
    ttk.Button(boutons, text="Planning par défaut",
               command=lambda: (remplir(DEFAUT["creneaux"]), marquer())).pack(side="left", padx=6)
    lbl_modif.pack(anchor="w", pady=(4, 0))
    remplir(lire_config()["creneaux"])
    montrer_mode()

    # --- journal
    cadre_j = ttk.LabelFrame(principal, text="Journal", padding=6)
    cadre_j.pack(fill="both", expand=True, pady=(8, 0))
    txt = tk.Text(cadre_j, height=8, wrap="none", font=("TkFixedFont", 9), state="disabled")
    txt.pack(fill="both", expand=True)
    dernier_journal = [None]

    stations_maj = [0.0]

    def afficher_stations():
        """Stations distinctes reçues dans la dernière heure, par bande (relu toutes les 30 s)."""
        if time.monotonic() - stations_maj[0] < 30:
            return
        stations_maj[0] = time.monotonic()
        vues = stations_par_bande(dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1))
        morceaux = [f"{b} {len(vues[b])}" for b in BANDES if b in vues]
        total = len(set().union(*vues.values())) if vues else 0
        lbl_stations.config(text="Stations reçues (dernière heure) : " + (
            "  ·  ".join(morceaux) + f"   — {total} au total" if morceaux else "aucune"))

    def synchroniser(cfg):
        """Cases et compteurs recalés sur la config : elle peut changer ailleurs (appli tablette, API)."""
        for p in ("nuit", "jour"):
            for b, v in vars_bandes[p].items():
                if v.get() != (b in cfg[p]):
                    v.set(b in cfg[p])
        for b, v in vars_rot.items():
            if v.get() != (b in cfg["rotation"]):
                v.set(b in cfg["rotation"])
        try:
            if isinstance(racine.focus_get(), ttk.Spinbox):
                return                          # saisie en cours dans un compteur : ne pas l'écraser
        except (KeyError, tk.TclError):
            pass
        en_synchro[0] = True
        try:
            for var, cle in ((var_vide, "vide_cycles"), (var_max, "max_min"),
                             (var_cycles, "cycles"), (var_rot_vide, "rot_vide")):
                if var.get() != str(cfg[cle]):
                    var.set(str(cfg[cle]))
        finally:
            en_synchro[0] = False

    def rafraichir():
        try:
            with open(ETAT, encoding="utf-8") as f:
                e = json.load(f)
            vieux = (dt.datetime.now() - dt.datetime.fromisoformat(e["maj"])).total_seconds() > 10
        except (OSError, ValueError, KeyError):
            e, vieux = {}, True

        if vieux:
            lbl_bande.config(text="Planificateur arrêté")
            lbl_creneau.config(text="Le service bandes-wspr ne tourne pas.")
            lbl_attente.config(text="")
            lbl_decompte.config(text="")
        else:
            if e.get("freq"):
                lbl_bande.config(text=f"{e.get('bande') or 'hors bande'} — {e['freq'] / 1000:,.3f} kHz"
                                 .replace(",", " ").replace(".", ","))
            else:
                lbl_bande.config(text="Poste injoignable")
            c, p = e.get("creneau"), e.get("prochain")
            pr = e.get("prop")
            if not e.get("auto"):
                texte = "Pause : bande choisie à la main"
            elif e.get("mode") == "propagation":
                if pr and pr.get("depuis"):
                    depuis = dt.datetime.fromisoformat(pr["depuis"]).astimezone()
                    c = pr.get("c", 0)
                    texte = (f"Mode auto ({e.get('periode')}) : {pr['bande']} depuis {depuis:%H:%M}, "
                             f"{c} cycle{'s' if c > 1 else ''}, {pr['n']} décodage{'s' if pr['n'] > 1 else ''}")
                else:
                    texte = f"Mode auto ({e.get('periode')}) : mise en route"
            elif e.get("mode") == "rotation":
                r = e.get("rot")
                if r and r.get("depuis"):
                    depuis = dt.datetime.fromisoformat(r["depuis"]).astimezone()
                    d = r.get("d", 0)
                    texte = (f"Mode rotation : {r['bande']} depuis {depuis:%H:%M}, "
                             f"{r['n']} cycle{'s' if r['n'] > 1 else ''} sur {r['cycles']}, "
                             f"{d} décodage{'s' if d > 1 else ''}")
                else:
                    texte = "Mode rotation : mise en route"
            else:
                texte = f"Créneau en cours : depuis {c['debut']} → {c['bande']}" if c else "Aucun créneau"
            if e.get("pause_tx"):
                depuis = dt.datetime.fromisoformat(e["pause_tx"])
                texte = f"Pause émission depuis {depuis:%H:%M} : changements de bande suspendus   ·   " + texte
            if e.get("lever"):
                lv = dt.datetime.fromisoformat(e["lever"]).astimezone()
                cc = dt.datetime.fromisoformat(e["coucher"]).astimezone()
                lbl_soleil.config(text=f"Soleil à la station : lever {lv:%H:%M}, coucher {cc:%H:%M} (heure locale). "
                                       f"En ce moment : {e.get('periode')}. Les bandes cochées sont parcourues "
                                       "dans l'ordre, de la plus basse à la plus haute.")
            if p and e.get("auto") and e.get("mode") == "planifie":
                quand = dt.datetime.fromisoformat(p["quand"])
                jour = "" if quand.date() == dt.date.today() else " (demain)"
                texte += f"   ·   prochain : {p['debut']}{jour} → {p['bande']}"
            lbl_creneau.config(text=texte)
            lbl_decompte.config(text=decompte(e))
            lbl_attente.config(text=f"Passage sur {e['attente']} à la fin du cycle WSPR en cours (minute impaire)"
                               if e.get("attente") else "")
        lbl_erreur.config(text=("Erreur : " + e["erreur"]) if e.get("erreur") and not vieux else "")

        for nom, (c, rond) in voyants.items():
            actif = subprocess.run(["systemctl", "is-active", nom], capture_output=True, text=True).stdout.strip()
            c.itemconfigure(rond, fill="#2e9d4f" if actif == "active" else "#c0392b")

        j = e.get("journal") or []
        if j != dernier_journal[0]:
            dernier_journal[0] = j
            txt.config(state="normal")
            txt.delete("1.0", "end")
            txt.insert("end", "\n".join(reversed(j)))
            txt.config(state="disabled")
        if e and var_auto.get() != e.get("auto", var_auto.get()) and not vieux:
            var_auto.set(e["auto"])
        cfg_lue = lire_config()
        synchroniser(cfg_lue)
        montrer_pause(cfg_lue["pause_tx"])
        mode_cfg = cfg_lue["mode"]
        if var_mode.get() != mode_cfg:
            var_mode.set(mode_cfg)
            montrer_mode()
        afficher_calage()
        afficher_stations()
        racine.after(1000, rafraichir)

    rafraichir()
    racine.mainloop()


if __name__ == "__main__":
    if "--service" in sys.argv:
        service()
    elif "--api" in sys.argv:
        i = sys.argv.index("--api")
        api(int(sys.argv[i + 1]) if len(sys.argv) > i + 1 else PORT_API)
    else:
        fenetre()
