#!/usr/bin/env python3
"""Bandes WSPR : change la bande de l'ATS Mini selon l'heure, pour suivre la propagation.

    bandes_wspr.py            fenêtre : planning horaire, bande actuelle, passage manuel
    bandes_wspr.py --service  planificateur (service systemd « bandes-wspr »)

Le poste est piloté par rigctld (service « rigctld-ats », 127.0.0.1:4532), partagé avec
WSJT-X réglé sur « Hamlib NET rigctl ». Les changements automatiques se font juste avant
un nouveau cycle WSPR (fin de minute impaire) pour ne jamais couper une réception.

Le planning est en heure locale ; chaque créneau dure jusqu'au début du suivant, le
dernier de la journée se prolonge jusqu'au premier du lendemain.
"""

import datetime as dt
import json
import os
import socket
import subprocess
import sys
import time

CONFIG = os.path.expanduser("~/.config/bandes-wspr.json")
ETAT = os.path.expanduser("~/.local/state/bandes-wspr/etat.json")
RIGCTLD = ("127.0.0.1", 4532)
SERVICES = ["rigctld-ats", "calage-ats", "bandes-wspr"]
CALAGE = os.path.expanduser("~/.config/calage-ats.json")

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
    return cfg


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


def regler_bande(bande):
    freq = BANDES[bande][0]
    r = rig(f"F {freq}")
    if r != "RPRT 0":
        raise RuntimeError(f"réglage fréquence refusé ({r})")
    r = rig("M USB 0")
    if r != "RPRT 0":
        raise RuntimeError(f"réglage du mode USB refusé ({r})")
    lue = lire_frequence()
    if lue != freq:
        raise RuntimeError(f"le poste indique {lue} Hz au lieu de {freq} Hz")
    return freq


def fin_de_cycle(t):
    """Vrai pendant les dernières secondes d'un cycle WSPR (minute impaire, après 55 s) :
    l'émission (110,6 s) et l'enregistrement de WSJT-X sont finis, le suivant n'a pas commencé."""
    return t.minute % 2 == 1 and t.second >= 55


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
    auto_avant = None
    freq, erreur, dernier_poll = None, None, 0

    while True:
        now = dt.datetime.now()
        cfg = lire_config()
        actif, debut, prochain, t_prochain = creneau_actif(cfg, now)
        cle = f"{debut:%Y-%m-%d %H:%M} {actif['bande']}" if actif else None

        if cfg["auto"] != auto_avant:
            if auto_avant is not None:
                note("Changement automatique " + ("repris" if cfg["auto"] else "mis en pause"))
            applique, auto_avant = None, cfg["auto"]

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
        if cfg["auto"] and actif and cle != applique and freq is not None:
            voulu = BANDES[actif["bande"]][0]
            if freq == voulu:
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
            "creneau": actif,
            "prochain": dict(prochain, quand=t_prochain.isoformat(timespec="minutes")) if prochain else None,
            "attente": attente,
            "erreur": erreur,
            "journal": journal,
        })
        time.sleep(1)


# ---------------------------------------------------------------- fenêtre

def fenetre():
    import tkinter as tk
    from tkinter import messagebox, ttk

    racine = tk.Tk(className="bandes-wspr")
    racine.title("Bandes WSPR — ATS Mini")
    racine.minsize(560, 600)
    style = ttk.Style()
    style.configure("Grand.TLabel", font=("TkDefaultFont", 20, "bold"))
    style.configure("Titre.TLabel", font=("TkDefaultFont", 10, "bold"))

    principal = ttk.Frame(racine, padding=12)
    principal.pack(fill="both", expand=True)

    # --- état
    cadre_etat = ttk.LabelFrame(principal, text="Poste", padding=10)
    cadre_etat.pack(fill="x")
    lbl_bande = ttk.Label(cadre_etat, text="…", style="Grand.TLabel")
    lbl_bande.pack(anchor="w")
    lbl_creneau = ttk.Label(cadre_etat, text="")
    lbl_creneau.pack(anchor="w", pady=(4, 0))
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

    ttk.Checkbutton(principal, text="Changement automatique selon le planning",
                    variable=var_auto, command=basculer_auto).pack(anchor="w", pady=(10, 0))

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

    # --- planning
    cadre_plan = ttk.LabelFrame(principal, text="Planning (heure locale)", padding=8)
    cadre_plan.pack(fill="x", pady=(8, 0))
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

    # --- journal
    cadre_j = ttk.LabelFrame(principal, text="Journal", padding=6)
    cadre_j.pack(fill="both", expand=True, pady=(8, 0))
    txt = tk.Text(cadre_j, height=8, wrap="none", font=("TkFixedFont", 9), state="disabled")
    txt.pack(fill="both", expand=True)
    dernier_journal = [None]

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
        else:
            if e.get("freq"):
                lbl_bande.config(text=f"{e.get('bande') or 'hors bande'} — {e['freq'] / 1000:,.3f} kHz"
                                 .replace(",", " ").replace(".", ","))
            else:
                lbl_bande.config(text="Poste injoignable")
            c, p = e.get("creneau"), e.get("prochain")
            texte = "Pause : bande choisie à la main" if not e.get("auto") else (
                f"Créneau en cours : depuis {c['debut']} → {c['bande']}" if c else "Aucun créneau")
            if p and e.get("auto"):
                quand = dt.datetime.fromisoformat(p["quand"])
                jour = "" if quand.date() == dt.date.today() else " (demain)"
                texte += f"   ·   prochain : {p['debut']}{jour} → {p['bande']}"
            lbl_creneau.config(text=texte)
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
        afficher_calage()
        racine.after(1000, rafraichir)

    rafraichir()
    racine.mainloop()


if __name__ == "__main__":
    if "--service" in sys.argv:
        service()
    else:
        fenetre()
