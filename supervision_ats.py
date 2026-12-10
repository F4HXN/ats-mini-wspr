#!/usr/bin/env python3
"""Supervision ATS Mini : trafic CAT des logiciels qui pilotent le poste (WSJT-X, Bandes WSPR,
Poste ATS…), commande par commande, avec sa réponse en clair.

Lit l'état publié par le relais calage-ats :
  - sur la machine de la station : http://127.0.0.1:8079/etat (direct) ;
  - ailleurs : http://<hôte>:8078/trafic (relayé par l'API de Bandes WSPR, lecture seule).

    python3 supervision_ats.py [hôte]        hôte par défaut : la machine locale
"""

import datetime as dt
import json
import sys
import tkinter as tk
import urllib.request
from tkinter import ttk

HOTE = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
ADRESSES = ["http://127.0.0.1:8079/etat", f"http://{HOTE}:8078/trafic"]
PERIODE_MS = 1000
LIGNES_MAX = 2000
LECTURES = {"f", "m", "t", "v", "s", "l", "get_freq", "get_mode", "get_ptt", "get_vfo", "get_split_vfo",
            "get_level", "\\get_freq", "\\get_mode", "\\get_ptt", "\\get_vfo", "\\get_level",
            "\\chk_vfo", "\\get_powerstat", "\\dump_state", "\\get_split_vfo", "i", "j", "\\get_rit"}

NIVEAUX = {"STRENGTH": "S-mètre", "RFPOWER": "puissance RF", "RFPOWER_METER": "wattmètre",
           "RFPOWER_METER_WATTS": "wattmètre (W)", "ALC": "ALC", "SWR": "ROS", "AF": "volume",
           "SQL": "squelch", "RF": "gain HF", "PREAMP": "préampli", "ATT": "atténuateur",
           "AGC": "AGC", "NR": "réduction de bruit", "MICGAIN": "gain micro", "COMP": "compresseur"}


def mhz(v):
    try:
        f = float(v)
    except ValueError:
        return v
    return f"{f / 1e6:,.6f}".replace(",", " ").rstrip("0").rstrip(".") + " MHz"


def en_clair(cmd):
    """Commande rigctld → texte lisible."""
    c = cmd.strip()
    if c.startswith(("+", ";", "|", ",")) and len(c) > 1:
        c = c[1:]
    p = c.split()
    if not p:
        return ""
    t = p[0]
    a = p[1:]
    if t in ("f", "\\get_freq", "get_freq"):
        return "Lecture fréquence"
    if t in ("F", "\\set_freq", "set_freq"):
        return "Fréquence → " + (mhz(a[0]) if a else "?")
    if t in ("m", "\\get_mode"):
        return "Lecture mode"
    if t in ("M", "\\set_mode"):
        return "Mode → " + " ".join(a[:1]) + (f" (filtre {a[1]} Hz)" if len(a) > 1 and a[1] not in ("0", "-1") else "")
    if t in ("t", "\\get_ptt"):
        return "Lecture PTT"
    if t in ("T", "\\set_ptt"):
        return "PTT → " + ("ÉMISSION" if a and a[0] != "0" else "réception")
    if t in ("v", "\\get_vfo"):
        return "Lecture VFO"
    if t in ("V", "\\set_vfo"):
        return "VFO → " + " ".join(a)
    if t in ("s", "\\get_split_vfo"):
        return "Lecture split"
    if t in ("S", "\\set_split_vfo"):
        return "Split → " + ("oui" if a and a[0] != "0" else "non") + (f" ({a[1]})" if len(a) > 1 else "")
    if t in ("l", "\\get_level"):
        return "Lecture " + NIVEAUX.get(a[0], a[0]) if a else "Lecture niveau"
    if t in ("L", "\\set_level"):
        return (NIVEAUX.get(a[0], a[0]) + " → " + " ".join(a[1:])) if a else "Réglage niveau"
    if t in ("\\chk_vfo",):
        return "Test du mode VFO"
    if t in ("\\dump_state",):
        return "Capacités du poste (connexion)"
    if t in ("\\get_powerstat",):
        return "Lecture alimentation"
    if t in ("\\set_powerstat",):
        return "Alimentation → " + " ".join(a)
    if t in ("q", "Q", "\\quit"):
        return "Fin de connexion"
    return c


def reponse_en_clair(cmd, rep):
    r = rep.strip()
    if r.startswith("RPRT"):
        code = r.split()[1] if len(r.split()) > 1 else "?"
        return "OK" if code == "0" else f"erreur {r[5:]}"
    c = cmd.strip().lstrip("+;|,").split()
    t = c[0] if c else ""
    if t in ("f", "\\get_freq"):
        return mhz(r)
    if t in ("t", "\\get_ptt"):
        return "émission" if r not in ("0", "") else "réception"
    if t in ("l", "\\get_level") and len(c) > 1 and c[1] in ("RFPOWER", "AF", "SQL", "RF", "MICGAIN", "ALC"):
        try:
            return f"{float(r) * 100:.1f} %"
        except ValueError:
            return r
    if t in ("l", "\\get_level") and len(c) > 1 and c[1] == "STRENGTH":
        try:
            db = int(float(r))
            return f"S9{db:+d} dB" if db > 0 else f"S{max(0, 9 + db // 6)} ({db} dB)"
        except ValueError:
            return r
    return r


class Fenetre:
    def __init__(self, racine):
        self.r = racine
        self.dernier = 0
        self.adresse = None
        self.pause = tk.BooleanVar(value=False)
        self.masquer = tk.BooleanVar(value=True)
        self.derniere_cmd = {}        # (client, port) → dernière commande, pour lire la réponse
        racine.title(f"Supervision ATS Mini — {HOTE}")
        racine.geometry("1180x720")
        st = ttk.Style()
        st.configure("Treeview", rowheight=22)

        haut = ttk.Frame(racine, padding=(10, 8))
        haut.pack(fill="x")
        self.lbl_source = ttk.Label(haut, text="ATS Mini", font=("TkDefaultFont", 13, "bold"))
        self.lbl_source.pack(side="left")
        self.lbl_corr = ttk.Label(haut, text="", foreground="#0076a5")
        self.lbl_corr.pack(side="left", padx=20)
        ttk.Button(haut, text="Effacer", command=self.effacer).pack(side="right")
        ttk.Checkbutton(haut, text="Figer", variable=self.pause).pack(side="right", padx=8)
        ttk.Checkbutton(haut, text="Masquer les lectures (f, m, t, l…)", variable=self.masquer,
                        command=self.effacer).pack(side="right", padx=8)
        self.lbl_lien = ttk.Label(racine, text="", foreground="#777", padding=(10, 0))
        self.lbl_lien.pack(fill="x")

        cadre = ttk.LabelFrame(racine, text="Logiciels connectés", padding=6)
        cadre.pack(fill="x", padx=10, pady=6)
        self.clients = ttk.Treeview(cadre, columns=("nom", "port", "depuis", "cmd"), show="headings", height=4)
        for col, titre, l in (("nom", "Logiciel", 300), ("port", "Port du relais", 160),
                              ("depuis", "Connecté depuis", 160), ("cmd", "Commandes", 120)):
            self.clients.heading(col, text=titre)
            self.clients.column(col, width=l, anchor="w")
        self.clients.pack(fill="x")

        cadre2 = ttk.LabelFrame(racine, text="Trafic CAT", padding=6)
        cadre2.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        cols = ("heure", "logiciel", "sens", "brut", "clair")
        self.trafic = ttk.Treeview(cadre2, columns=cols, show="headings")
        for col, titre, l in (("heure", "Heure", 95), ("logiciel", "Logiciel", 170),
                              ("sens", "", 30), ("brut", "Commande / réponse", 260), ("clair", "En clair", 380)):
            self.trafic.heading(col, text=titre)
            self.trafic.column(col, width=l, anchor="w", stretch=col == "clair")
        barre = ttk.Scrollbar(cadre2, orient="vertical", command=self.trafic.yview)
        self.trafic.configure(yscrollcommand=barre.set)
        self.trafic.pack(side="left", fill="both", expand=True)
        barre.pack(side="right", fill="y")
        self.trafic.tag_configure("cmd", foreground="#1a2733")
        self.trafic.tag_configure("rep", foreground="#5a6b78")
        self.trafic.tag_configure("ptt", background="#fdecea", foreground="#a93226")
        self.trafic.tag_configure("ecrit", foreground="#0076a5")
        self.trafic.tag_configure("err", foreground="#c0392b")
        self.lire()

    def effacer(self):
        self.trafic.delete(*self.trafic.get_children())

    def charger(self):
        essais = [self.adresse] if self.adresse else ADRESSES
        for a in essais:
            try:
                with urllib.request.urlopen(f"{a}?depuis={self.dernier}", timeout=3) as r:
                    d = json.load(r)
                self.adresse = a
                return d
            except (OSError, ValueError) as ex:
                err = ex
        self.adresse = None
        raise OSError(err)

    def lire(self):
        try:
            d = self.charger()
            self.lbl_lien.config(text=f"Lecture : {self.adresse}", foreground="#777")
            self.afficher(d)
        except OSError as ex:
            self.lbl_lien.config(text=f"Relais injoignable : {ex}", foreground="#c0392b")
        self.r.after(PERIODE_MS, self.lire)

    def afficher(self, d):
        c = d.get("correction") or {}
        if c.get("ppm") is not None:
            self.lbl_corr.config(text=f"Correction ATS Mini : {c['ppm']:+.2f} ppm" + (" (auto)" if c.get("auto") else ""))
        self.clients.delete(*self.clients.get_children())
        for cl in sorted(d.get("clients", []), key=lambda x: x.get("depuis", 0)):
            depuis = dt.datetime.fromtimestamp(cl["depuis"]).strftime("%d/%m %H:%M:%S")
            self.clients.insert("", "end", values=(cl["nom"], cl.get("port"), depuis, cl.get("commandes", 0)))
        if d.get("dernier", 0) < self.dernier:       # relais redémarré
            self.dernier = 0
        evts = d.get("trafic", [])
        if evts:
            self.dernier = evts[-1]["n"]
        if self.pause.get():
            return
        bas = self.trafic.yview()[1] > 0.98
        for e in evts:
            cle = (e["client"], e.get("port"))
            if e["sens"] == "→":
                self.derniere_cmd[cle] = e["texte"]
                tete = e["texte"].strip().lstrip("+;|,").split()[:1]
                lecture = bool(tete) and tete[0] in LECTURES
                clair = en_clair(e["texte"])
            else:
                cmd = self.derniere_cmd.get(cle, "")
                tete = cmd.strip().lstrip("+;|,").split()[:1]
                lecture = bool(tete) and tete[0] in LECTURES
                clair = reponse_en_clair(cmd, e["texte"])
            if lecture and self.masquer.get():
                continue
            if e["sens"] == "→":
                tag = "ptt" if clair.startswith("PTT") else ("cmd" if lecture else "ecrit")
            else:
                tag = "err" if clair.startswith("erreur") else "rep"
            heure = dt.datetime.fromtimestamp(e["t"]).strftime("%H:%M:%S.%f")[:-4]
            self.trafic.insert("", "end", values=(heure, e["client"], e["sens"], e["texte"], clair), tags=(tag,))
        enfants = self.trafic.get_children()
        if len(enfants) > LIGNES_MAX:
            self.trafic.delete(*enfants[:len(enfants) - LIGNES_MAX])
        if bas and evts:
            self.trafic.yview_moveto(1.0)


if __name__ == "__main__":
    racine = tk.Tk(className="supervision-ats")
    import os
    icone = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icones", "supervision-ats.png")
    if os.path.exists(icone):
        racine.iconphoto(True, tk.PhotoImage(file=icone))
    Fenetre(racine)
    racine.mainloop()
