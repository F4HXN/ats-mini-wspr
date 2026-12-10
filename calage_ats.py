#!/usr/bin/env python3
"""Calage ATS : correction automatique du décalage en fréquence de l'ATS Mini d'après WSPR.

Service « calage-ats » :
  - relais rigctld : écoute 127.0.0.1:4532 (WSJT-X, Bandes WSPR, Poste ATS Mini) et passe au
    vrai rigctld (127.0.0.1:4533) en corrigeant les fréquences dans les deux sens : les
    logiciels voient la fréquence vraie, le poste reçoit la fréquence corrigée ;
  - mesure : toutes les 10 minutes, compare les fréquences des stations décodées par WSJT-X
    (ALL_WSPR.TXT) avec la médiane des autres stations d'écoute pour le même spot
    (base publique wspr.live), et en déduit l'erreur du poste, bande par bande ;
  - après une nouvelle mesure, réaccorde le poste entre deux cycles WSPR.

L'erreur de l'ATS Mini n'est pas proportionnelle à la fréquence (mesuré le 05/12/2026 : environ
−70 Hz sur 20 m et +70 Hz sur 40 m, effet du BFO plutôt que du quartz) : chaque bande a sa propre
correction (etat["bandes"]), mesurée sur ses propres spots. « ppm » sert aux bandes pas encore mesurées.

Supervision : chaque commande CAT qui passe par le relais (et sa réponse) est notée avec le
logiciel qui l'envoie ; GET http://127.0.0.1:8079/etat?depuis=N (local seulement) rend les
logiciels connectés, la correction et le trafic après N. L'API de Bandes WSPR le relaie sur le
réseau (/trafic) pour la fenêtre supervision_ats.py.

Convention : e = (fréquence vraie − fréquence affichée) / fréquence affichée.
Pour recevoir la fréquence vraie T, on affiche D = T / (1 + e).
"""

import collections
import datetime as dt
import glob
import json
import os
import re
import socket
import statistics
import threading
import time
import urllib.parse
import urllib.request

ECOUTE = ("127.0.0.1", 4532)
RIGCTLD = ("127.0.0.1", 4533)
FICHIER = os.path.expanduser("~/.config/calage-ats.json")
ALL_WSPR = os.path.expanduser("~/.local/share/WSJT-X/ALL_WSPR.TXT")
WSPR_LIVE = "https://db1.wspr.live/"

INTERVALLE = 600        # s entre deux mesures
FENETRE = 3600          # s de spots pris en compte
DELAI_BASE = 360        # s : les spots des autres stations arrivent avec quelques minutes de retard
MIN_SPOTS = 5           # spots comparés au minimum pour corriger
MIN_AUTRES = 3          # autres stations au minimum par spot
SEUIL_HZ = 0.7          # écart résiduel en dessous duquel on ne touche à rien
MAX_PPM = 50            # garde-fou

verrou = threading.Lock()
etat = {"ppm": 0.0, "bandes": {}, "auto": True, "depuis": None, "mesure": None, "historique": [],
        "a_reaccorder": False}

# Limites des bandes (Hz) pour savoir quelle correction appliquer
LIMITES = {
    "160m": (1800000, 2000000), "80m": (3500000, 3800000), "60m": (5250000, 5450000),
    "40m": (7000000, 7300000), "30m": (10100000, 10150000), "20m": (14000000, 14350000),
    "17m": (18068000, 18168000), "15m": (21000000, 21450000), "12m": (24890000, 24990000),
    "10m": (28000000, 29700000),
}


def bande_de(freq):
    for nom, (bas, haut) in LIMITES.items():
        if bas <= freq <= haut:
            return nom
    return None


def ppm_pour(freq, correction=None):
    """Correction (ppm) à appliquer à cette fréquence : celle de sa bande si elle est mesurée."""
    c = correction or etat
    b = bande_de(freq)
    if b and b in c.get("bandes", {}):
        return c["bandes"][b]["ppm"]
    return c.get("ppm", 0.0)


def instantane():
    """Copie de la correction actuelle, pour réaccorder le poste après un changement."""
    return {"ppm": etat["ppm"], "bandes": json.loads(json.dumps(etat.get("bandes", {})))}


def charger():
    try:
        with open(FICHIER, encoding="utf-8") as f:
            etat.update(json.load(f))
    except (OSError, ValueError):
        pass


def sauver():
    tmp = FICHIER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(etat, f, ensure_ascii=False, indent=2)
    os.replace(tmp, FICHIER)


def relire_auto():
    """La fenêtre Bandes WSPR peut changer « auto » et « ppm » (remise à zéro) : relire le fichier."""
    try:
        with open(FICHIER, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return
    with verrou:
        etat["auto"] = d.get("auto", True)
        if d.get("raz") and d["raz"] != etat.get("raz"):
            etat["raz"] = d["raz"]
            etat["a_reaccorder"] = instantane()
            etat["ppm"] = 0.0
            etat["bandes"] = {}
            etat["depuis"] = maintenant_iso()
            print("Correction remise à zéro depuis la fenêtre", flush=True)
            sauver()


def maintenant_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def vers_poste(vraie):
    vraie = float(vraie)
    return int(round(vraie / (1 + ppm_pour(vraie) * 1e-6)))


def vers_logiciel(affichee):
    affichee = float(affichee)
    return int(round(affichee * (1 + ppm_pour(affichee) * 1e-6)))


# ---------------------------------------------------------------- relais rigctld

SET_FREQ = {"F", "\\set_freq", "I", "\\set_split_freq"}
GET_FREQ = {"f", "\\get_freq", "i", "\\get_split_freq"}
CLE_FREQ = re.compile(r"^((?:TX )?Freq(?:uency)?:\s*)(\d+(?:\.\d+)?)\s*$")
NOMBRE = re.compile(r"^\d+(?:\.\d+)?$")
vus = set()


# ---------------------------------------------------------------- supervision

ECOUTE_SUPERVISION = ("127.0.0.1", 8079)
trafic = collections.deque(maxlen=1500)     # {"n", "t", "client", "port", "sens", "texte"}
connectes = {}                              # id → {"nom", "port", "depuis", "commandes"}
verrou_trafic = threading.Lock()
compteur = [0, 0]                           # dernier n du trafic, dernier id de client


def nom_client(sc):
    """Logiciel à l'autre bout d'une connexion locale : retrouvé par son socket dans /proc."""
    try:
        port = sc.getpeername()[1]
        locale = f":{port:04X}"                 # côté client de la connexion : port local = port distant vu ici
        inode = None
        for table in ("/proc/net/tcp", "/proc/net/tcp6"):
            with open(table) as f:
                next(f)
                for ligne in f:
                    c = ligne.split()
                    if c[1].endswith(locale) and c[2].endswith(f":{sc.getsockname()[1]:04X}"):
                        inode = c[9]
                        break
            if inode:
                break
        if not inode:
            return f"client :{port}"
        lien = f"socket:[{inode}]"
        for fd in glob.glob("/proc/[0-9]*/fd/*"):
            try:
                if os.readlink(fd) != lien:
                    continue
            except OSError:
                continue
            pid = fd.split("/")[2]
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                arguments = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
            nom = os.path.basename(arguments[0]) if arguments else "?"
            script = next((os.path.basename(a) for a in arguments[1:] if a.endswith(".py")), "")
            if nom == "wsjtx":
                return "WSJT-X"
            if script == "bandes_wspr.py":
                return "Bandes WSPR (service)" if "--service" in arguments else "Bandes WSPR"
            if script == "poste_ats.py":
                return "Poste ATS"
            if nom in ("sshd", "ssh") or nom.startswith("sshd"):
                return "PC distant (SSH)"
            return script or nom
        return f"client :{port}"
    except (OSError, ValueError, IndexError):
        return "client"


def noter(ident, sens, texte):
    with verrou_trafic:
        compteur[0] += 1
        c = connectes.get(ident, {})
        trafic.append({"n": compteur[0], "t": round(time.time(), 3), "client": c.get("nom", "?"),
                       "port": c.get("port"), "sens": sens, "texte": texte})
        if sens == "→" and c:
            c["commandes"] += 1


def supervision():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlparse

    class Requete(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            u = urlparse(self.path)
            if u.path not in ("/", "/etat"):
                self.send_error(404)
                return
            try:
                depuis = int(parse_qs(u.query).get("depuis", ["0"])[0])
            except ValueError:
                depuis = 0
            with verrou_trafic:
                evts = [e for e in trafic if e["n"] > depuis]
                clients = [dict(c, id=i) for i, c in connectes.items()]
            with verrou:
                correction = {"ppm": etat.get("ppm"), "bandes": etat.get("bandes", {}),
                              "auto": etat.get("auto"), "mesure": etat.get("mesure")}
            corps = json.dumps({
                "heure": time.time(), "dernier": compteur[0],
                "clients": clients, "correction": correction, "trafic": evts[-800:],
            }, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(corps)))
            self.end_headers()
            self.wfile.write(corps)

        def log_message(self, *args):
            pass

    ThreadingHTTPServer(ECOUTE_SUPERVISION, Requete).serve_forever()


def client(sc):
    try:
        sb = socket.create_connection(RIGCTLD, timeout=10)
    except OSError as ex:
        print(f"rigctld (4533) injoignable : {ex}", flush=True)
        sc.close()
        return
    sb.settimeout(None)
    with verrou_trafic:
        compteur[1] += 1
        ident = compteur[1]
        connectes[ident] = {"nom": nom_client(sc), "port": ECOUTE[1],
                            "depuis": round(time.time(), 1), "commandes": 0}
    attentes = collections.deque()       # réponses de lecture de fréquence à corriger : "etendu" / "simple"

    def montant():
        f = sc.makefile("rb")
        try:
            for brut in f:
                ligne = brut.decode(errors="replace").rstrip("\r\n")
                noter(ident, "→", ligne)
                pre, reste = "", ligne.lstrip()
                if reste[:1] in "+;|,":
                    pre, reste = reste[0], reste[1:]
                mots = reste.split()
                if mots:
                    nom = mots[0]
                    if nom not in vus:
                        vus.add(nom)
                        print(f"Commande vue : {nom}", flush=True)
                    if nom in SET_FREQ and len(mots) >= 2 and NOMBRE.match(mots[-1]):
                        mots[-1] = str(vers_poste(mots[-1]))
                        ligne = pre + " ".join(mots)
                    elif nom in GET_FREQ:
                        attentes.append("etendu" if pre else "simple")
                sb.sendall((ligne + "\n").encode())
        except OSError:
            pass
        finally:
            for s in (sb, sc):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def descendant():
        f = sb.makefile("rb")
        try:
            for brut in f:
                ligne = brut.decode(errors="replace").rstrip("\r\n")
                if attentes:
                    if ligne.startswith("RPRT"):
                        if attentes[0] == "etendu" or ligne.strip() != "RPRT 0":
                            attentes.popleft()
                    elif attentes[0] == "etendu":
                        m = CLE_FREQ.match(ligne)
                        if m:
                            ligne = m.group(1) + str(vers_logiciel(m.group(2)))
                    elif NOMBRE.match(ligne.strip()):
                        ligne = str(vers_logiciel(ligne.strip()))
                        attentes.popleft()
                noter(ident, "←", ligne)
                sc.sendall((ligne + "\n").encode())
        except OSError:
            pass
        finally:
            for s in (sb, sc):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    t = threading.Thread(target=montant, daemon=True)
    t.start()
    descendant()
    t.join(2)
    with verrou_trafic:
        connectes.pop(ident, None)
    sb.close()
    sc.close()


def relais():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(ECOUTE)
    srv.listen(16)
    print(f"Relais rigctld {ECOUTE[0]}:{ECOUTE[1]} → {RIGCTLD[1]}, correction {etat['ppm']:+.3f} ppm", flush=True)
    while True:
        sc, _ = srv.accept()
        threading.Thread(target=client, args=(sc,), daemon=True).start()


# ---------------------------------------------------------------- liaison directe au poste

def poste(cmd):
    with socket.create_connection(RIGCTLD, timeout=5) as s:
        s.sendall((cmd + "\n").encode())
        d = b""
        while not d.endswith(b"\n"):
            b = s.recv(256)
            if not b:
                break
            d += b
    return d.decode().strip()


def reaccorder(ancienne):
    """Garde la même fréquence vraie avec la nouvelle correction (ancienne = instantane() d'avant)."""
    affichee = int(float(poste("f")))
    vraie = round(affichee * (1 + ppm_pour(affichee, ancienne) * 1e-6))
    nouvelle = vers_poste(vraie)
    if nouvelle != affichee:
        r = poste(f"F {nouvelle}")
        print(f"Réaccord : {vraie} Hz vrais → affichage {affichee} → {nouvelle} ({r})", flush=True)


# ---------------------------------------------------------------- mesure d'après WSPR

def spots_locaux(depuis, jusqua):
    spots = []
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
                if not (depuis <= t <= jusqua) or "." in ind or not re.match(r"^[A-Z0-9/]{3,}$", ind):
                    continue
                spots.append((t, ind, freq))
    except OSError:
        pass
    return spots


def requete(sql):
    url = WSPR_LIVE + "?query=" + urllib.parse.quote(sql + " FORMAT JSON")
    req = urllib.request.Request(url, headers={"User-Agent": "calage-ats"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["data"]


def debut_bande(b, now):
    """Spots pris en compte : la dernière heure, et seulement après le dernier changement de la bande."""
    debut = now - dt.timedelta(seconds=FENETRE)
    depuis = etat.get("bandes", {}).get(b, {}).get("depuis") or etat.get("depuis")
    if depuis:
        debut = max(debut, dt.datetime.fromisoformat(depuis) + dt.timedelta(minutes=2))
    return debut


def mesurer():
    """Renvoie {bande: (écart médian Hz, fréquence médiane, nombre de spots comparés)}."""
    now = dt.datetime.now(dt.timezone.utc)
    spots = [s for s in spots_locaux(now - dt.timedelta(seconds=FENETRE), now - dt.timedelta(seconds=DELAI_BASE))
             if bande_de(s[2]) and s[0] >= debut_bande(bande_de(s[2]), now)]
    if not spots:
        return {}
    heures = sorted({s[0] for s in spots})
    inds = sorted({s[1] for s in spots})
    donnees = requete(
        "SELECT time, tx_sign, frequency FROM wspr.rx WHERE time IN (%s) AND tx_sign IN (%s)" % (
            ",".join(f"'{h:%Y-%m-%d %H:%M:%S}'" for h in heures),
            ",".join("'" + i.replace("'", "") + "'" for i in inds)))
    autres = collections.defaultdict(list)
    for d in donnees:
        autres[(d["time"], d["tx_sign"])].append(float(d["frequency"]))
    par_bande = collections.defaultdict(lambda: ([], []))
    for t, ind, f in spots:
        liste = [x for x in autres.get((f"{t:%Y-%m-%d %H:%M:%S}", ind), []) if abs(x - f) < 1000]
        if len(liste) >= MIN_AUTRES:
            ecarts, freqs = par_bande[bande_de(f)]
            ecarts.append(f - statistics.median(liste))
            freqs.append(f)
    return {b: (statistics.median(e), statistics.median(f), len(e)) for b, (e, f) in par_bande.items()}


def boucle_mesure():
    prochaine = time.monotonic() + 30
    while True:
        relire_auto()
        now = dt.datetime.now()
        if etat["a_reaccorder"] and now.minute % 2 == 1 and now.second >= 55:
            ancienne = etat["a_reaccorder"] if isinstance(etat["a_reaccorder"], dict) else {"ppm": 0.0}
            try:
                reaccorder(ancienne)
            except Exception as ex:  # noqa: BLE001
                print(f"Réaccord impossible : {ex}", flush=True)
            with verrou:
                etat["a_reaccorder"] = False
                sauver()
        if time.monotonic() >= prochaine:
            prochaine = time.monotonic() + INTERVALLE
            try:
                resultats = mesurer()
            except Exception as ex:  # noqa: BLE001
                print(f"Mesure impossible : {ex}", flush=True)
                resultats = {}
            with verrou:
                quand = maintenant_iso()
                ancienne = instantane()
                change = False
                detail = {}
                for b, (r, f, n) in sorted(resultats.items()):
                    detail[b] = {"spots": n, "ecart_hz": round(r, 2)}
                    if n < MIN_SPOTS:
                        print(f"Mesure {b} : {n} spots, pas assez pour corriger", flush=True)
                        continue
                    avant = ppm_pour(f)
                    nouveau = avant - r / f * 1e6
                    msg = f"Mesure {b} : {n} spots, écart résiduel {r:+.1f} Hz à {f / 1e6:.4f} MHz"
                    if etat["auto"] and abs(r) >= SEUIL_HZ and abs(nouveau) <= MAX_PPM:
                        etat.setdefault("bandes", {})[b] = {"ppm": round(nouveau, 4), "depuis": quand}
                        change = True
                        msg += f" → correction {b} {avant:+.3f} → {nouveau:+.3f} ppm ({nouveau * f / 1e6:+.1f} Hz)"
                    print(msg, flush=True)
                    etat["historique"] = (etat["historique"] + [{
                        "quand": quand, "bande": b, "spots": n, "ecart_hz": round(r, 2),
                        "ppm": ppm_pour(f)}])[-300:]
                if change:
                    etat["a_reaccorder"] = ancienne
                principale = max(detail, key=lambda k: detail[k]["spots"]) if detail else None
                etat["mesure"] = {"quand": quand, "bandes": detail,
                                  "spots": detail[principale]["spots"] if principale else 0,
                                  "ecart_hz": detail[principale]["ecart_hz"] if principale else None,
                                  "bande": principale}
                sauver()
        time.sleep(1)


def main():
    charger()
    sauver()
    threading.Thread(target=boucle_mesure, daemon=True).start()
    threading.Thread(target=supervision, daemon=True).start()
    relais()


if __name__ == "__main__":
    main()
