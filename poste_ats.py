#!/usr/bin/env python3
"""Poste ATS Mini : commande du récepteur (fréquence, mode, volume, squelch, VFO, S-mètre).

Passe par rigctld (service « rigctld-ats », 127.0.0.1:4532), donc fonctionne en même temps
que WSJT-X et que le planificateur « Bandes WSPR ». Ce que le CAT TS-2000 du poste ne
permet pas (bande passante, AGC, pas d'accord du poste) reste à régler sur le poste.
"""

import json
import os
import queue
import socket
import threading
import time
import tkinter as tk
from tkinter import ttk

RIGCTLD = ("127.0.0.1", 4532)
CONFIG_WSPR = os.path.expanduser("~/.config/bandes-wspr.json")

PAS = [("10 Hz", 10), ("100 Hz", 100), ("1 kHz", 1000), ("5 kHz", 5000),
       ("9 kHz", 9000), ("10 kHz", 10000), ("100 kHz", 100000)]
MODES = ["LSB", "USB", "AM", "FM"]

# (libellé, fréquence Hz, mode)
RADIOAMATEUR = [
    ("160 m", 1840000, "LSB"), ("80 m", 3700000, "LSB"), ("60 m", 5357000, "USB"),
    ("40 m", 7100000, "LSB"), ("30 m", 10136000, "USB"), ("20 m", 14200000, "USB"),
    ("17 m", 18130000, "USB"), ("15 m", 21250000, "USB"), ("12 m", 24940000, "USB"),
    ("10 m", 28500000, "USB"),
]
FT8 = [
    ("160 m", 1840000), ("80 m", 3573000), ("60 m", 5357000), ("40 m", 7074000),
    ("30 m", 10136000), ("20 m", 14074000), ("17 m", 18100000), ("15 m", 21074000),
    ("12 m", 24915000), ("10 m", 28074000),
]
RADIODIFFUSION = [
    ("GO 162", 162000, "AM"), ("PO 1 MHz", 1000000, "AM"), ("75 m", 3950000, "AM"),
    ("49 m", 6000000, "AM"), ("41 m", 7300000, "AM"), ("31 m", 9600000, "AM"),
    ("25 m", 11800000, "AM"), ("22 m", 13700000, "AM"), ("19 m", 15400000, "AM"),
    ("16 m", 17700000, "AM"), ("13 m", 21600000, "AM"), ("FM 100", 100000000, "FM"),
]


def fmt_freq(hz):
    """14095600 → « 14 095,600 »."""
    khz, reste = divmod(int(hz), 1000)
    return f"{khz:,}".replace(",", " ") + f",{reste:03d}"


def s_metre(db):
    """STRENGTH de Hamlib (dB par rapport à S9) → « S7 » ou « S9+12 »."""
    if db is None:
        return "—"
    if db > 0:
        return f"S9+{db}"
    return f"S{max(0, round(9 + db / 6))}"


class Rig(threading.Thread):
    """Liaison rigctld (protocole étendu « + ») dans un fil à part : commandes en file,
    relecture de l'état toutes les 0,5 s."""

    def __init__(self, sur_etat, sur_erreur):
        super().__init__(daemon=True)
        self.file = queue.Queue()
        self.sur_etat, self.sur_erreur = sur_etat, sur_erreur
        self.sock, self.tampon = None, b""
        self.tour = 0

    def connecter(self):
        self.sock = socket.create_connection(RIGCTLD, timeout=4)
        self.tampon = b""

    def cmd(self, texte):
        """Envoie « +commande », renvoie (code RPRT, {clé: valeur})."""
        if self.sock is None:
            self.connecter()
        self.sock.sendall(("+" + texte + "\n").encode())
        lignes = []
        while True:
            while b"\n" not in self.tampon:
                bloc = self.sock.recv(1024)
                if not bloc:
                    raise ConnectionError("rigctld a fermé la connexion")
                self.tampon += bloc
            ligne, self.tampon = self.tampon.split(b"\n", 1)
            ligne = ligne.decode(errors="replace").strip()
            if ligne.startswith("RPRT"):
                code = int(ligne.split()[1])
                break
            lignes.append(ligne)
        valeurs = {}
        for l in lignes[1:]:
            if ":" in l:
                k, v = l.split(":", 1)
                valeurs[k.strip()] = v.strip()
            elif l:
                valeurs["valeur"] = l          # niveaux : valeur nue, sans étiquette
        return code, valeurs

    def run(self):
        while True:
            try:
                # commandes de l'utilisateur d'abord
                while True:
                    try:
                        c = self.file.get_nowait()
                    except queue.Empty:
                        break
                    code, _ = self.cmd(c)
                    if code != 0:
                        self.sur_erreur(f"Commande refusée par le poste : {c} (code {code})")
                etat = {}
                _, v = self.cmd("f")
                etat["freq"] = int(float(v.get("Frequency", 0)))
                _, v = self.cmd("m")
                etat["mode"] = v.get("Mode")
                _, v = self.cmd("l STRENGTH")
                etat["s"] = int(float(next(iter(v.values()), 0))) if v else None
                if self.tour % 4 == 0:
                    _, v = self.cmd("v")
                    etat["vfo"] = v.get("VFO")
                    _, v = self.cmd("l AF")
                    etat["af"] = float(next(iter(v.values()), 0)) if v else None
                    _, v = self.cmd("l SQL")
                    etat["sql"] = float(next(iter(v.values()), 0)) if v else None
                self.tour += 1
                self.sur_etat(etat)
                self.sur_erreur(None)
                time.sleep(0.5)
            except Exception as e:  # noqa: BLE001
                self.sur_erreur(f"rigctld injoignable ({e}) — nouvel essai…")
                try:
                    if self.sock:
                        self.sock.close()
                except OSError:
                    pass
                self.sock = None
                time.sleep(3)

    def envoyer(self, texte):
        self.file.put(texte)


def lire_wspr():
    try:
        with open(CONFIG_WSPR, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def ecrire_wspr(cfg):
    tmp = CONFIG_WSPR + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_WSPR)


def main():
    racine = tk.Tk(className="poste-ats")
    racine.title("Poste ATS Mini")
    try:                                    # icône de la fenêtre (dock, barre des tâches)
        racine.iconphoto(True, tk.PhotoImage(file=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                               "icones", "poste-ats.png")))
    except tk.TclError:
        pass
    racine.minsize(640, 560)
    style = ttk.Style()
    style.configure("Freq.TLabel", font=("TkFixedFont", 34, "bold"))
    style.configure("Info.TLabel", font=("TkDefaultFont", 12))

    etat = {"freq": None, "mode": None, "vfo": None, "s": None, "af": None, "sql": None}
    q_ui = queue.Queue()
    rig = Rig(lambda e: q_ui.put(("etat", e)), lambda m: q_ui.put(("err", m)))

    p = ttk.Frame(racine, padding=12)
    p.pack(fill="both", expand=True)

    # --- affichage
    haut = ttk.Frame(p)
    haut.pack(fill="x")
    lbl_freq = ttk.Label(haut, text="—", style="Freq.TLabel", cursor="sb_v_double_arrow")
    lbl_freq.pack(side="left")
    ttk.Label(haut, text=" kHz", style="Info.TLabel").pack(side="left", anchor="s", pady=(0, 10))
    lbl_mode = ttk.Label(haut, text="", style="Info.TLabel")
    lbl_mode.pack(side="right")

    smetre = tk.Canvas(p, height=26, highlightthickness=0, background="#1e1e1e")
    smetre.pack(fill="x", pady=(6, 0))
    lbl_s = ttk.Label(p, text="", style="Info.TLabel")
    lbl_s.pack(anchor="w")
    lbl_err = ttk.Label(p, text="", foreground="#c0392b", wraplength=600)
    lbl_err.pack(anchor="w")

    # --- accord
    accord = ttk.LabelFrame(p, text="Accord (molette sur la fréquence, flèches ←/→ du clavier)", padding=8)
    accord.pack(fill="x", pady=(8, 0))
    var_pas = tk.IntVar(value=1000)
    ligne = ttk.Frame(accord)
    ligne.pack(fill="x")
    ttk.Label(ligne, text="Pas :").pack(side="left")
    for nom, val in PAS:
        ttk.Radiobutton(ligne, text=nom, value=val, variable=var_pas).pack(side="left", padx=3)

    def regler(hz, mode=None):
        hz = max(100000, min(108000000, int(hz)))
        rig.envoyer(f"F {hz}")
        if mode:
            rig.envoyer(f"M {mode} 0")
        etat["freq"] = hz
        afficher()

    def decaler(n):
        if etat["freq"]:
            pas = var_pas.get()
            regler((etat["freq"] // pas + n) * pas if n > 0 else -(-etat["freq"] // pas + -n) * pas)

    ligne2 = ttk.Frame(accord)
    ligne2.pack(fill="x", pady=(6, 0))
    for txt, n in (("◀◀ ×10", -10), ("◀", -1), ("▶", 1), ("×10 ▶▶", 10)):
        ttk.Button(ligne2, text=txt, width=7, command=lambda n=n: decaler(n)).pack(side="left", padx=2)
    ttk.Label(ligne2, text="   Aller à").pack(side="left")
    var_saisie = tk.StringVar()
    saisie = ttk.Entry(ligne2, textvariable=var_saisie, width=12, justify="right")
    saisie.pack(side="left", padx=4)
    ttk.Label(ligne2, text="kHz").pack(side="left")

    def aller(*_):
        t = var_saisie.get().strip().replace(" ", "").replace(",", ".")
        try:
            khz = float(t)
        except ValueError:
            lbl_err.config(text=f"Fréquence invalide : « {var_saisie.get()} » (en kHz, ex. 14095.6)")
            return
        regler(round(khz * 1000))
        var_saisie.set("")

    saisie.bind("<Return>", aller)
    ttk.Button(ligne2, text="OK", width=4, command=aller).pack(side="left")

    def molette(ev):
        if getattr(ev, "num", None) == 4 or getattr(ev, "delta", 0) > 0:
            decaler(1)
        else:
            decaler(-1)

    for w in (lbl_freq, smetre):
        w.bind("<MouseWheel>", molette)
        w.bind("<Button-4>", molette)
        w.bind("<Button-5>", molette)
    racine.bind("<Right>", lambda e: None if racine.focus_get() is saisie else decaler(1))
    racine.bind("<Left>", lambda e: None if racine.focus_get() is saisie else decaler(-1))
    racine.bind("<Up>", lambda e: None if racine.focus_get() is saisie else decaler(10))
    racine.bind("<Down>", lambda e: None if racine.focus_get() is saisie else decaler(-10))

    # --- mode, VFO
    ligne3 = ttk.Frame(p)
    ligne3.pack(fill="x", pady=(8, 0))
    cadre_mode = ttk.LabelFrame(ligne3, text="Mode", padding=6)
    cadre_mode.pack(side="left")
    var_mode = tk.StringVar()
    for m in MODES:
        ttk.Radiobutton(cadre_mode, text=m, value=m, variable=var_mode,
                        command=lambda m=m: rig.envoyer(f"M {m} 0")).pack(side="left", padx=4)
    cadre_vfo = ttk.LabelFrame(ligne3, text="VFO", padding=6)
    cadre_vfo.pack(side="left", padx=(10, 0))
    var_vfo = tk.StringVar()
    for v in ("VFOA", "VFOB"):
        ttk.Radiobutton(cadre_vfo, text=v[-1], value=v, variable=var_vfo,
                        command=lambda v=v: rig.envoyer(f"V {v}")).pack(side="left", padx=4)

    # --- volume, squelch
    cadre_niv = ttk.LabelFrame(p, text="Niveaux", padding=6)
    cadre_niv.pack(fill="x", pady=(8, 0))
    curseurs = {}
    for i, (nom, niveau) in enumerate((("Volume", "AF"), ("Squelch", "SQL"))):
        ttk.Label(cadre_niv, text=nom, width=8).grid(row=i, column=0, sticky="w")
        var = tk.DoubleVar()
        lbl = ttk.Label(cadre_niv, width=5)
        lbl.grid(row=i, column=2)
        echelle = ttk.Scale(cadre_niv, from_=0, to=1, variable=var, orient="horizontal")
        echelle.grid(row=i, column=1, sticky="ew", padx=6)
        curseurs[niveau] = {"var": var, "lbl": lbl, "touche": 0.0}

        def bouge(_v, niveau=niveau, var=var, lbl=lbl):
            curseurs[niveau]["touche"] = time.monotonic()
            lbl.config(text=f"{round(var.get() * 100)} %")

        def lache(_e, niveau=niveau, var=var):
            curseurs[niveau]["touche"] = time.monotonic()
            rig.envoyer(f"L {niveau} {var.get():.3f}")

        echelle.configure(command=bouge)
        echelle.bind("<ButtonRelease-1>", lache)
    cadre_niv.columnconfigure(1, weight=1)

    # --- raccourcis
    onglets = ttk.Notebook(p)
    onglets.pack(fill="x", pady=(8, 0))
    for titre, liste in (("Radioamateur (BLU)", RADIOAMATEUR),
                         ("FT8", [(n, f, "USB") for n, f in FT8]),
                         ("Radiodiffusion", RADIODIFFUSION)):
        f = ttk.Frame(onglets, padding=6)
        onglets.add(f, text=titre)
        for i, (nom, hz, mode) in enumerate(liste):
            ttk.Button(f, text=nom, width=9, command=lambda hz=hz, mode=mode: regler(hz, mode)).grid(
                row=i // 6, column=i % 6, padx=2, pady=2)

    # --- planning WSPR
    cadre_w = ttk.Frame(p)
    cadre_w.pack(fill="x", pady=(8, 0))
    var_wspr = tk.BooleanVar()
    lbl_wspr = ttk.Label(cadre_w, text="")

    def basculer_wspr():
        cfg = lire_wspr()
        if cfg is not None:
            cfg["auto"] = var_wspr.get()
            ecrire_wspr(cfg)

    chk = ttk.Checkbutton(cadre_w, text="Planning « Bandes WSPR » actif (il reprend la main à chaque créneau)",
                          variable=var_wspr, command=basculer_wspr)
    chk.pack(anchor="w")
    lbl_wspr.pack(anchor="w")

    # --- rafraîchissement
    def afficher():
        f = etat["freq"]
        lbl_freq.config(text=fmt_freq(f) if f else "—")
        vfo = (etat["vfo"] or "")[-1:]
        lbl_mode.config(text=f"{etat['mode'] or ''}   VFO {vfo}" if etat["mode"] else "")
        if etat["mode"] in MODES:
            var_mode.set(etat["mode"])
        if etat["vfo"]:
            var_vfo.set(etat["vfo"])
        s = etat["s"]
        smetre.delete("all")
        larg = max(smetre.winfo_width(), 100)
        if s is not None:
            x = (min(max(s, -54), 60) + 54) / 114 * larg
            x9 = 54 / 114 * larg
            smetre.create_rectangle(0, 4, min(x, x9), 22, fill="#2e9d4f", width=0)
            if x > x9:
                smetre.create_rectangle(x9, 4, x, 22, fill="#c0392b", width=0)
        for k, nom in ((-48, "1"), (-36, "3"), (-24, "5"), (-12, "7"), (0, "9"), (20, "+20"), (40, "+40"), (60, "+60")):
            x = (k + 54) / 114 * larg
            smetre.create_line(x, 0, x, 4, fill="#bbbbbb")
            smetre.create_text(x, 14, text=nom, fill="#dddddd", font=("TkDefaultFont", 8), anchor="e" if k == 60 else "center")
        lbl_s.config(text=f"Signal : {s_metre(s)}" if s is not None else "")
        for niveau, cle in (("AF", "af"), ("SQL", "sql")):
            c = curseurs[niveau]
            if etat[cle] is not None and time.monotonic() - c["touche"] > 3:
                c["var"].set(etat[cle])
                c["lbl"].config(text=f"{round(etat[cle] * 100)} %")

    def boucle():
        try:
            while True:
                genre, val = q_ui.get_nowait()
                if genre == "etat":
                    etat.update(val)
                    afficher()
                else:
                    if val or not lbl_err.cget("text").startswith("Fréquence invalide"):
                        lbl_err.config(text=val or "")
        except queue.Empty:
            pass
        cfg = lire_wspr()
        if cfg is None:
            chk.state(["disabled"])
            lbl_wspr.config(text="")
        else:
            chk.state(["!disabled"])
            var_wspr.set(bool(cfg.get("auto")))
            lbl_wspr.config(text="Attention : le planning WSPR remettra sa bande au prochain créneau."
                            if cfg.get("auto") else "")
        racine.after(200, boucle)

    rig.start()
    boucle()
    racine.mainloop()


if __name__ == "__main__":
    main()
