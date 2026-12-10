# ATS Mini WSPR

Logiciels Linux pour faire du récepteur **ATS Mini** (ESP32-S3 + SI4732, firmware
[esp32-si4732/ats-mini](https://github.com/esp32-si4732/ats-mini) v2.48 ou plus récent)
une station d'écoute **WSPR** autonome avec WSJT-X, pilotée en CAT.

| Logiciel | Rôle |
|---|---|
| `poste_ats.py` — **Poste ATS Mini** | interface graphique de commande du poste |
| `bandes_wspr.py` — **Bandes WSPR** | changement de bande selon un planning horaire (propagation) |
| `calage_ats.py` — **Calage ATS** | correction automatique de la fréquence d'après les spots WSPR |
| `supervision_ats.py` — **Supervision ATS Mini** | trafic CAT des logiciels connectés, en clair |

![Poste ATS Mini](captures/poste-ats-mini.png)
![Bandes WSPR](captures/bandes-wspr.png)

## Principe

```
ATS Mini (USB, CAT Kenwood TS-2000)
   └─ rigctld  127.0.0.1:4533           (Hamlib, modèle 2014, 115200 bauds)
        └─ calage_ats.py  127.0.0.1:4532 (relais qui corrige la fréquence)
             ├─ WSJT-X  (« Hamlib NET rigctl », 127.0.0.1:4532)
             ├─ bandes_wspr.py
             └─ poste_ats.py
```

Tous les logiciels passent par rigctld : ils fonctionnent en même temps sans se gêner.

### Poste ATS Mini

Fréquence à la molette ou aux flèches (pas de 10 Hz à 100 kHz), saisie en kHz, modes
LSB/USB/AM/FM, VFO A/B, volume, squelch, S-mètre, raccourcis (bandes amateur BLU, FT8,
radiodiffusion), bascule du planning WSPR. La bande passante, l'AGC et le pas du poste
ne sont pas accessibles par le CAT et restent à régler sur le poste.

### Bandes WSPR

Trois modes, au choix dans la fenêtre :

- **mode planifié** : planning en heure locale, modifiable dans la fenêtre ; par défaut
  07:30 → 40 m, 10:30 → 20 m, 15:30 → 40 m, 18:00 → 80 m ;
- **mode auto (propagation)** : une liste de bandes pour la nuit (par défaut 80, 60 et
  40 m) et une pour le jour (40, 30, 20, 17, 15, 12 et 10 m). Le jour va du lever au
  coucher du soleil, calculés pour la station (`STATION`, latitude et longitude, à
  adapter dans `bandes_wspr.py`). Le poste passe à la bande suivante après N cycles
  WSPR entiers où WSJT-X n'a rien décodé (lu dans `ALL_WSPR.TXT` ; par défaut 2 cycles),
  après 1 h sinon. WSJT-X écrit ses décodages quelques secondes après la fin d'un cycle :
  le changement se fait donc à la fin du cycle suivant (6 min environ sur une bande muette
  avec 2 cycles). Le nombre de cycles et la durée maximale se règlent dans la fenêtre.
  Une bande changée à la main est suivie ;
- **mode rotation** : les bandes cochées (par défaut 40, 30 et 20 m) sont parcourues
  tour à tour, de la plus basse à la plus haute, en changeant de bande tous les N cycles
  WSPR (un cycle = 2 min ; par défaut 5 cycles, soit 10 min), sans tenir compte du jour
  et de la nuit. Une bande muette est quittée plus tôt : après X cycles entiers sans
  aucun décodage (par défaut 2, X inférieur au nombre de cycles par bande, 0 = jamais),
  à la fin du cycle suivant comme en mode auto. Une bande changée à la main est suivie ;

Dans tous les modes :

- changement uniquement entre deux cycles WSPR (fin de minute impaire, seconde ≥ 55) ;
- décompte jusqu'au prochain changement de bande ;
- nombre de stations différentes reçues dans la dernière heure, bande par bande (`ALL_WSPR.TXT`) ;
- passage manuel immédiat sur une bande (l'automatique se met en pause) ; journal ;
- `bandes_wspr.py --service` : le planificateur (service systemd), sans fenêtre ;
- `bandes_wspr.py --api [port]` : petite API HTTP (port 8078 par défaut) pour piloter Bandes WSPR
  depuis une tablette : `GET /etat` (bande, décompte, réglages, stations reçues, services),
  `POST /manuel {"bande": "20m"}`, `POST /suivante`, `POST /reglages {"mode": "rotation", "auto": true, …}`.
  Sans mot de passe : à n'ouvrir qu'au réseau local (pare-feu).

Réglages : `~/.config/bandes-wspr.json`.

### Calage ATS : correction de fréquence d'après WSPR

Chaque station WSPR décodée est aussi reçue par d'autres stations d'écoute : la base
publique [wspr.live](https://wspr.live) donne leurs fréquences. Toutes les 10 minutes,
`calage_ats.py` compare les décodages de WSJT-X de la dernière heure (`ALL_WSPR.TXT`)
à la médiane des autres stations (au moins 5 spots, chacun vu par au moins 3 autres
stations) et corrige si l'écart dépasse 0,7 Hz. Le poste est réaccordé entre deux cycles.

La correction est transparente : les logiciels voient la vraie fréquence, le poste reçoit
la fréquence corrigée. L'erreur de l'ATS Mini n'est **pas proportionnelle** à la fréquence
(mesuré : environ −70 Hz sur 20 m et +70 Hz sur 40 m), d'où **une correction par bande**,
mesurée sur les spots de cette bande. Les bandes pas encore mesurées utilisent une
correction globale en ppm.

![Écran de l'ATS Mini : 7038,529 kHz affiché pour 7038,600 kHz vrais](captures/ats-mini-ecran.png)

État et réglages : `~/.config/calage-ats.json` (affichés et modifiables dans Bandes WSPR :
mise à jour automatique, remise à zéro).

## Installation

Dépendances : Python 3 avec Tkinter, Hamlib (`rigctld`), WSJT-X.

```sh
sudo apt install python3-tk libhamlib-utils wsjtx
sudo git clone https://github.com/F4HXN/ats-mini-wspr /opt/ats-mini-wspr
```

1. Dans `systemd/*.service`, remplacer `User=radio` par votre utilisateur ; dans
   `systemd/rigctld-ats.service`, mettre le chemin du poste (`ls /dev/serial/by-id/`).
2. Installer et démarrer les services :
   ```sh
   sudo cp /opt/ats-mini-wspr/systemd/*.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now rigctld-ats calage-ats bandes-wspr
   ```
   API pour la tablette (facultatif) : `sudo systemctl enable --now bandes-wspr-api`, et ouvrir
   le port 8078 au réseau local seulement, par exemple `sudo ufw allow from 192.168.1.0/24 to any port 8078 proto tcp`.
3. Lanceurs, icônes et dock : `sh /opt/ats-mini-wspr/bureau/installer.sh` (sans sudo, par l'utilisateur
   de la station). Il installe les lanceurs dans le menu et sur le bureau, et les ajoute au dock sous
   GNOME / Ubuntu ; ailleurs, épingler la fenêtre ouverte au dock.
4. WSJT-X : Réglages → Radio → *Hamlib NET rigctl*, serveur `127.0.0.1:4532`, mode USB.

## Supervision ATS Mini

`supervision_ats.py` (lanceur « Supervision ATS Mini ») montre le trafic CAT qui passe par le relais
calage-ats : logiciels connectés (WSJT-X, Bandes WSPR, Poste ATS…), correction de fréquence,
et chaque commande avec sa réponse, en clair (« Fréquence → 7.0386 MHz »…).
Les lectures répétitives (f, m, t, l…) peuvent être masquées.

- Le relais publie l'état sur 127.0.0.1:8079 (local seulement) ;
- l'API de Bandes WSPR le relaie en lecture seule : `GET http://<hôte>:8078/trafic?depuis=N`.

Sur la machine de la station, la fenêtre lit le port local ; depuis un autre PC :
`python3 supervision_ats.py <hôte>`.

## Licence

MIT — F4HXN
