#!/usr/bin/env bash
# ==========================================================================
#  ÉTAPE 4 (Linux) — mise en service. À lancer avec sudo :
#      sudo scripts_linux/4_demarrage_automatique.sh
#  - crée le service systemd « frequentation-gares » : le tableau de bord démarre
#    avec le serveur et repart tout seul s'il s'arrête ;
#  - pare-feu : derrière nginx (address = "127.0.0.1"), le port de Streamlit reste FERMÉ ;
#    sans proxy, il est ouvert (firewalld ou ufw, s'il y en a un) ;
#  - démarre le tableau de bord.
#  Le service tourne avec le compte qui a lancé sudo (pas avec root).
#
#  Page d'admin des événements (second service, à part du tableau de bord public) :
#      sudo scripts_linux/4_demarrage_automatique.sh admin
#  - crée le compte système « frequentation-admin » et son dossier /var/lib/frequentation-gares
#    (réglages, identifiants, et evenements/ : les images ajoutées par la page) ;
#  - crée le service systemd « frequentation-gares-admin » (127.0.0.1:8502, derrière nginx) :
#    il ne peut écrire que dans son dossier ; le code et le tableau de bord restent hors de sa portée.
# ==========================================================================
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/commun.sh"
cd "$RACINE"
[ "$(id -u)" -eq 0 ] || { echo "[ERREUR] Lancer avec sudo : sudo $0"; exit 1; }
[ -x .venv/bin/python ] || { echo "[ERREUR] Installer d'abord : scripts_linux/2_installer_sur_le_serveur.sh"; exit 1; }

if [ "${1:-}" = "admin" ]; then
  COMPTE_ADMIN="${COMPTE_ADMIN:-frequentation-admin}"
  DOSSIER_ADMIN="${DOSSIER_ADMIN:-/var/lib/frequentation-gares}"
  PORT_ADMIN="${PORT_ADMIN:-8502}"
  UNITE_ADMIN=/etc/systemd/system/frequentation-gares-admin.service

  id -u "$COMPTE_ADMIN" >/dev/null 2>&1 || useradd --system --home-dir "$DOSSIER_ADMIN" --shell /usr/sbin/nologin "$COMPTE_ADMIN"
  install -d -m 0755 -o "$COMPTE_ADMIN" -g "$COMPTE_ADMIN" "$DOSSIER_ADMIN" "$DOSSIER_ADMIN/evenements"
  install -d -m 0700 -o "$COMPTE_ADMIN" -g "$COMPTE_ADMIN" "$DOSSIER_ADMIN/.streamlit"
  if ! sudo -u "$COMPTE_ADMIN" test -r "$RACINE/admin_evenements.py" || ! sudo -u "$COMPTE_ADMIN" test -x "$RACINE/.venv/bin/python"; then
    echo "[ERREUR] Le compte $COMPTE_ADMIN ne peut pas lire le projet ($RACINE)."
    echo "         Installer le projet dans un dossier lisible par tous (ex. /opt/frequentation_gares), ou ouvrir"
    echo "         les droits de lecture des dossiers parents, puis relancer."
    exit 1
  fi

  # Réglages Streamlit du service (écrits une seule fois : les modifications faites ensuite sont gardées)
  if [ ! -f "$DOSSIER_ADMIN/.streamlit/config.toml" ]; then
    cat > "$DOSSIER_ADMIN/.streamlit/config.toml" <<CONF
# Page d'admin des événements : réglages du serveur Streamlit
[server]
port = $PORT_ADMIN
address = "127.0.0.1"       # joignable SEULEMENT par nginx (HTTPS)
headless = true
fileWatcherType = "none"
runOnSave = false
maxUploadSize = 5           # images de 5 Mo au plus
enableXsrfProtection = true # jeton anti-falsification de requête (XSRF/CSRF)
enableCORS = true

[browser]
gatherUsageStats = false

[client]
toolbarMode = "viewer"
showErrorDetails = "none"   # aucune trace Python dans le navigateur (elles vont dans journalctl)

[theme]
base = "light"
primaryColor = "#7D142F"
backgroundColor = "#F2F5FA"
secondaryBackgroundColor = "#FFFFFF"
textColor = "#0B1F55"
CONF
  fi
  # Identifiants : un modèle à remplir, lisible par le seul compte du service (jamais dans le dépôt Git)
  if [ ! -f "$DOSSIER_ADMIN/.streamlit/secrets.toml" ]; then
    cat > "$DOSSIER_ADMIN/.streamlit/secrets.toml" <<'SECRETS'
# Identifiants de la page d'admin des événements (service frequentation-gares-admin).
# Ce ne sont PAS ceux du tableau de bord : le tableau de bord n'a jamais ce compte d'écriture.

[admin.comptes]
# nom du compte = empreinte du mot de passe (jamais le mot de passe lui-même), donnée par :
#     <projet>/.venv/bin/python <projet>/admin_evenements.py --empreinte
# admin = 'pbkdf2_sha256$600000$...'

[sqlserver_admin]
serveur = 'NOM_DU_SERVEUR'          # avec instance ou port si besoin : 'SRV-DWH01\SQL2019' ou '10.0.0.5,1433'
base = 'NOM_DE_LA_BASE'             # base qui contient dbo.ref_evenements
utilisateur = 'tdb_evenements'      # compte limité : outils/table_ref_evenements.sql, bloc 5 bis
mot_de_passe = 'A_RENSEIGNER'
pilote = 'ODBC Driver 18 for SQL Server'
chiffrement = 'yes'
faire_confiance_certificat = 'yes'
SECRETS
  fi
  chown "$COMPTE_ADMIN:$COMPTE_ADMIN" "$DOSSIER_ADMIN/.streamlit/config.toml" "$DOSSIER_ADMIN/.streamlit/secrets.toml"
  chmod 644 "$DOSSIER_ADMIN/.streamlit/config.toml"
  chmod 600 "$DOSSIER_ADMIN/.streamlit/secrets.toml"

  cat > "$UNITE_ADMIN" <<UNIT
[Unit]
Description=Page d'admin des evenements - Frequentation des gares (Streamlit, port $PORT_ADMIN)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$COMPTE_ADMIN
Group=$COMPTE_ADMIN
WorkingDirectory=$DOSSIER_ADMIN
Environment=HOME=$DOSSIER_ADMIN
Environment=PYTHONIOENCODING=utf-8
Environment=PYTHONUNBUFFERED=1
Environment=PATH=$ANACONDA/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$RACINE/.venv/bin/python -m streamlit run $RACINE/admin_evenements.py
Restart=always
RestartSec=15
# Durcissement : tout le disque en lecture seule, sauf le dossier du service (images, réglages)
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=$DOSSIER_ADMIN
ProtectHome=read-only
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
UMask=0022

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now frequentation-gares-admin.service

  echo
  echo "Service « frequentation-gares-admin » actif (compte $COMPTE_ADMIN, 127.0.0.1:$PORT_ADMIN)."
  echo "À faire, une fois :"
  echo "  1. Mot de passe : $RACINE/.venv/bin/python $RACINE/admin_evenements.py --empreinte"
  echo "     puis coller la ligne obtenue dans $DOSSIER_ADMIN/.streamlit/secrets.toml, section [admin.comptes]."
  echo "  2. Compte SQL : renseigner [sqlserver_admin] dans ce même fichier (compte tdb_evenements, créé par le DBA)."
  echo "  3. sudo systemctl restart frequentation-gares-admin"
  echo "  4. Vérifier : cd $DOSSIER_ADMIN && sudo -u $COMPTE_ADMIN $RACINE/.venv/bin/python $RACINE/verifier_installation.py --admin"
  echo "  5. nginx : second bloc « server » de securite/nginx_frequentation.conf (accès réservé au réseau interne)."
  echo "  6. parametres.toml : vérifier [evenements] dossier_images = \"$DOSSIER_ADMIN/evenements\","
  echo "     puis redémarrer le tableau de bord : sudo systemctl restart frequentation-gares"
  echo "Journal : journalctl -u frequentation-gares-admin -f"
  exit 0
fi
COMPTE="${SUDO_USER:-$(stat -c %U "$RACINE")}"
UNITE=/etc/systemd/system/frequentation-gares.service

cat > "$UNITE" <<UNIT
[Unit]
Description=Tableau de bord Frequentation des gares (Streamlit, port $PORT)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$COMPTE
WorkingDirectory=$RACINE
Environment=PYTHONIOENCODING=utf-8
Environment=PYTHONUNBUFFERED=1
Environment=PATH=$ANACONDA/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$RACINE/.venv/bin/python -m streamlit run app.py
Restart=always
RestartSec=15
# Durcissement : pas d'élévation de droits, /usr /boot /etc en lecture seule, /tmp privé
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
UMask=0077

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable --now frequentation-gares.service

# Identifiants lisibles par le seul compte du service
[ -f .streamlit/secrets.toml ] && chown "$COMPTE" .streamlit/secrets.toml && chmod 600 .streamlit/secrets.toml

if [ "$ADRESSE" = "127.0.0.1" ]; then
  # Derrière nginx : le port de Streamlit ne doit pas être joignable depuis le réseau
  if command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    firewall-cmd --permanent --remove-port=$PORT/tcp >/dev/null 2>&1 || true
    firewall-cmd --permanent --add-service=http --add-service=https && firewall-cmd --reload
  elif command -v ufw >/dev/null 2>&1 && ufw status | grep -q active; then
    ufw delete allow $PORT/tcp >/dev/null 2>&1 || true
    ufw allow 80/tcp && ufw allow 443/tcp
  fi
else
  if command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    firewall-cmd --permanent --add-port=$PORT/tcp && firewall-cmd --reload
  elif command -v ufw >/dev/null 2>&1 && ufw status | grep -q active; then
    ufw allow $PORT/tcp
  fi
fi

echo
echo "Service « frequentation-gares » actif (compte $COMPTE)."
if [ "$ADRESSE" = "127.0.0.1" ]; then
  echo "Streamlit écoute sur 127.0.0.1:$PORT ; accès des utilisateurs : https://NOM_DNS/ (proxy nginx, voir securite/)"
else
  echo "Adresse : http://$(hostname -f 2>/dev/null || hostname):$PORT"
fi
echo "Journal : journalctl -u frequentation-gares -f      Arrêt : sudo scripts_linux/5_arreter.sh"
