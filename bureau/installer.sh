#!/bin/sh
# Installe les lanceurs (menu des applications, bureau) et les ajoute au dock (GNOME / Ubuntu).
# À lancer par l'utilisateur de la station, sans sudo :  sh /opt/ats-mini-wspr/bureau/installer.sh
set -e
depot=$(cd "$(dirname "$0")/.." && pwd)
apps="$HOME/.local/share/applications"
icones="$HOME/.local/share/icons/hicolor"
mkdir -p "$apps" "$icones/scalable/apps" "$icones/128x128/apps"
for n in bandes-wspr poste-ats supervision-ats; do
    cp "$depot/icones/$n.svg" "$icones/scalable/apps/$n.svg"
    cp "$depot/icones/$n.png" "$icones/128x128/apps/$n.png"
    # chemin complet de l'icône : affichée même si le thème d'icônes n'est pas relu
    sed -e "s#/opt/ats-mini-wspr#$depot#" -e "s#^Icon=.*#Icon=$icones/scalable/apps/$n.svg#" \
        "$depot/bureau/$n.desktop" > "$apps/$n.desktop"
    bureau=$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Bureau")
    if [ -d "$bureau" ]; then
        cp "$apps/$n.desktop" "$bureau/" && chmod +x "$bureau/$n.desktop"
        gio set "$bureau/$n.desktop" metadata::trusted true 2>/dev/null || true
    fi
done
rm -f "$icones/icon-theme.cache"
update-desktop-database -q "$apps" 2>/dev/null || true

# Dock GNOME : ajout aux favoris s'ils n'y sont pas déjà.
if gsettings get org.gnome.shell favorite-apps >/dev/null 2>&1; then
    fav=$(gsettings get org.gnome.shell favorite-apps)
    for n in bandes-wspr poste-ats supervision-ats; do
        case "$fav" in
            *"'$n.desktop'"*) ;;
            "@as []") fav="['$n.desktop']" ;;
            *) fav=$(echo "$fav" | sed "s/]\$/, '$n.desktop']/") ;;
        esac
    done
    gsettings set org.gnome.shell favorite-apps "$fav"
    echo "Lanceurs installés et ajoutés au dock."
else
    echo "Lanceurs installés. Dock non GNOME : clic droit sur l'icône de la fenêtre ouverte → épingler."
fi
