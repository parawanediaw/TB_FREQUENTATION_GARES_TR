"""
Lecture des réglages du tableau de bord.

    parametres.toml           → réglages de l'application (mode, horaires, événements, zones, fichiers SQL)
    .streamlit/secrets.toml   → identifiants de connexion à SQL Server (jamais partagés)
    reglages_tableau_de_bord.json (dossier des images) → réglages changés dans la page d'admin, sans déploiement :
                                 ils remplacent ceux de parametres.toml (logo, pages du menu, horaires, alertes…)

Ce module ne dépend pas de Streamlit : il sert aussi au script verifier_installation.py.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

try:  # Python 3.11 et plus
    import tomllib as _tomllib

    def _lire_toml(texte: str) -> dict:
        return _tomllib.loads(texte)
except ModuleNotFoundError:  # Python 3.9 / 3.10 : paquet « toml », installé avec Streamlit
    import toml as _toml

    def _lire_toml(texte: str) -> dict:
        return _toml.loads(texte)


DOSSIER = Path(__file__).resolve().parent
FICHIER_PARAMETRES = DOSSIER / "parametres.toml"
FICHIER_SECRETS = DOSSIER / ".streamlit" / "secrets.toml"

MODES = ("reel", "demo")
FICHIERS_SQL = {
    "validations": "sql/1_validations.sql",
    "previsions": "sql/2_previsions.sql",
    "gares": "sql/3_gares.sql",
    "gtfs": "sql/4_gtfs_horaires.sql",
    "evenements": "sql/5_evenements.sql",
}


class ErreurParametres(Exception):
    """Réglage absent ou invalide : le message dit quoi corriger, et où."""


def lire_texte(chemin: Path) -> str:
    """Lit un fichier texte enregistré en UTF-8 (avec ou sans BOM) ou en UTF-16 (SSMS, Bloc-notes)."""
    brut = chemin.read_bytes()
    if brut.startswith((b"\xff\xfe", b"\xfe\xff")):
        return brut.decode("utf-16")
    try:
        return brut.decode("utf-8-sig")
    except UnicodeDecodeError:
        return brut.decode("cp1252")


def _plages_horaires(valeur, ou: str) -> list[tuple[int, int]]:
    if not isinstance(valeur, list) or len(valeur) != 7:
        raise ErreurParametres(f"{ou} : il faut 7 paires [ouverture, fermeture], du lundi au dimanche.")
    plages = []
    for i, p in enumerate(valeur):
        if not (isinstance(p, list) and len(p) == 2 and all(type(x) is int for x in p) and 0 <= p[0] < p[1] <= 24):
            raise ErreurParametres(f"{ou} : la paire n° {i + 1} doit ressembler à [5, 23] (heures entières, 24 = minuit).")
        plages.append((p[0], p[1]))
    return plages


@dataclass
class Parametres:
    # [application]
    mode: str = "demo"
    afficher_pages_simulees: bool = False
    page_suivi: bool = True          # pages du menu (réglables aussi dans la page d'admin)
    page_charge: bool = True
    page_tv_menu: bool = True        # « Écran TV » dans le menu ; l'adresse directe ?page=tv reste toujours valable
    page_comparaison: bool = True    # page « Comparaison des événements » (les visiteurs choisissent les événements)
    rafraichissement_secondes: int = 60
    alerte_retard_minutes: int = 45
    decalage_utc_heures: float = 0.0
    # [historique]
    semaines_reference: int = 4
    # [horaires]
    horaires_normaux: list = field(default_factory=lambda: [(5, 23)] * 6 + [(6, 22)])
    # [evenements]  (les événements eux-mêmes sont dans la table ref_evenements)
    evt_afficher: bool = True
    evt_jours_avant: int = 7         # l'onglet de l'événement apparaît N jours avant le début…
    evt_jours_apres: int = 7         # … et reste N jours après la fin
    evt_connexion: str = "validations"  # serveur où se trouve ref_evenements : "validations" ou "previsions"
    evt_dossier_images: str = ""     # dossier des images ajoutées par la page d'admin (vide : assets/evenements/ seulement)
    evt_reaffiches: list = field(default_factory=list)  # codes d'événements terminés dont l'onglet reste au menu (page d'admin)
    # [exploitation]
    parc_rames: int = 8
    capacite_rame: int = 568
    retard_simule_max: int = 4
    # [zones]
    zones: dict = field(default_factory=dict)
    # [base]
    lecture_non_bloquante: bool = True
    # [securite]
    afficher_details_erreurs: bool = False
    # .streamlit/secrets.toml → [sqlserver]
    connexion: dict = field(default_factory=dict)
    connexion_previsions: dict = field(default_factory=dict)
    connexion_gtfs: dict = field(default_factory=dict)
    # Logo sur le bordeaux (barres latérales, connexion) : "couleurs" = logo intact sur une carte blanche (par défaut),
    # "blanc" = version blanche posée sur le bordeaux. Les deux fichiers sont livrés : on bascule dans la page d'admin.
    logo_fond_rouge: str = "couleurs"
    # Images choisies dans la page d'admin (noms de fichiers du dossier des images ; vide : celles du projet)
    logo_rouge: str = ""             # logo blanc, posé sur le bordeaux quand logo_fond_rouge = "blanc"
    logo_clair: str = ""             # logo en couleurs, posé sur un fond clair (en-tête de l'écran TV)
    banniere: str = ""               # bannière de l'en-tête quand aucun événement n'est mis en avant
    # Réglages de la page d'admin appliqués par-dessus parametres.toml (voir lire_reglages_tdb)
    reglages_tdb: dict = field(default_factory=dict)
    reglages_version: int = 0
    reglages_jeton: str = ""
    # Informations de diagnostic
    origine: str = "valeurs par défaut"
    avertissements: list = field(default_factory=list)

    # ── Fichiers SQL ──
    def chemin_sql(self, nom: str) -> Path:
        return DOSSIER / FICHIERS_SQL[nom]

    def lire_sql(self, nom: str) -> str:
        chemin = self.chemin_sql(nom)
        if not chemin.exists():
            raise ErreurParametres(f"Fichier introuvable : {FICHIERS_SQL[nom]}")
        return lire_texte(chemin)

    def signature(self) -> str:
        """Empreinte du mode, de la base visée et des requêtes : change dès qu'un fichier SQL est modifié,
        ce qui vide le cache des données sans redémarrer l'application."""
        h = hashlib.sha1(self.mode.encode())
        for connexion in (self.connexion, self.connexion_previsions, self.connexion_gtfs):
            for cle in ("serveur", "base", "utilisateur"):
                h.update(str(connexion.get(cle, "")).encode())
        for nom in FICHIERS_SQL:
            chemin = self.chemin_sql(nom)
            h.update(chemin.read_bytes() if chemin.exists() else b"-")
        return h.hexdigest()[:16]

    # ── Images des événements ──
    @property
    def dossier_images_serveur(self) -> Path | None:
        """Dossier du serveur où la page d'admin range les images ([evenements] dossier_images), ou None.
        Un chemin relatif part du dossier du projet."""
        if not self.evt_dossier_images:
            return None
        d = Path(self.evt_dossier_images).expanduser()
        return d if d.is_absolute() else DOSSIER / d

    # ── Connexion ──
    def _connexion_de(self, cible: str) -> dict:
        if cible == "evenements":
            cible = self.evt_connexion
        return self.connexion_previsions if cible == "previsions" else (self.connexion_gtfs if cible == "gtfs" else self.connexion)

    def chaine_connexion(self, cible: str = "validations") -> str:
        if cible == "evenements":
            cible = self.evt_connexion
        section = "sqlserver_previsions" if cible == "previsions" else ("sqlserver_gtfs" if cible == "gtfs" else "sqlserver")
        return chaine_connexion_sql(self._connexion_de(cible), f".streamlit/secrets.toml (section [{section}])",
                                    "Tableau de bord frequentation")

    @property
    def delai_connexion(self) -> int:
        return int(self.connexion.get("delai_connexion_secondes", 10))

    @property
    def delai_requete(self) -> int:
        return int(self.connexion.get("delai_requete_secondes", 60))

    def description_connexion(self, cible: str = "validations") -> str:
        c = self._connexion_de(cible)
        return f"serveur {c.get('serveur', '?')}, base {c.get('base', '?')}, utilisateur {c.get('utilisateur', '?')}"


def chaine_connexion_sql(c: dict, ou: str, application: str, lecture_seule: bool = True) -> str:
    """Chaîne de connexion ODBC d'une section d'identifiants (serveur, base, utilisateur, mot_de_passe…).
    ou : où se trouve la section, repris dans le message d'erreur. lecture_seule : False pour la page d'admin."""
    manquants = [k for k in ("serveur", "base", "utilisateur", "mot_de_passe") if not str(c.get(k, "")).strip()]
    if manquants:
        raise ErreurParametres(f"Identifiants SQL Server incomplets dans {ou} : " + ", ".join(manquants) + " manquant(s).")

    def brut(v) -> str:  # valeur protégée par des accolades (mot de passe avec ; ou =)
        return "{" + str(v).replace("}", "}}") + "}"

    return (f"DRIVER={brut(c.get('pilote', 'ODBC Driver 17 for SQL Server'))};"
            f"SERVER={c['serveur']};DATABASE={c['base']};"
            f"UID={brut(c['utilisateur'])};PWD={brut(c['mot_de_passe'])};"
            f"Encrypt={c.get('chiffrement', 'no')};"
            f"TrustServerCertificate={c.get('faire_confiance_certificat', 'yes')};"
            + ("ApplicationIntent=ReadOnly;" if lecture_seule else "")
            + f"APP={application}")


VERSION_STREAMLIT_MIN = (1, 53)  # la même que requirements.txt (1.53 : largeur de la barre latérale réglable)
VERSION_PROJET = "v7.4 · 30/12/2026"  # affichée par la page d'admin et par verifier_installation.py


def probleme_version_streamlit() -> str:
    """Message si le Streamlit de ce Python est plus ancien que celui du projet, sinon "". Cas typique : lancement
    avec le Python d'Anaconda au lieu de l'environnement .venv du projet, d'où des erreurs Python peu claires
    comme « unexpected keyword argument 'key' »."""
    try:
        import streamlit
        version = str(streamlit.__version__)
        if tuple(int(x) for x in re.findall(r"\d+", version)[:2]) >= VERSION_STREAMLIT_MIN:
            return ""
    except Exception:
        return ""
    minimum = ".".join(map(str, VERSION_STREAMLIT_MIN))
    return (f"Streamlit {version} est trop ancien pour ce projet : il faut la version {minimum} ou plus "
            f"(requirements.txt). Python utilisé : {sys.executable}. Lancez l'application avec l'environnement .venv "
            "du projet : scripts\\3_lancer.bat (tableau de bord) ou scripts\\3_lancer.bat admin (page d'admin) sous "
            "Windows, les scripts du dossier scripts_linux sous Linux. Pas encore de .venv ? Dans le dossier du projet, "
            "sur un PC avec Internet : python -m venv .venv puis .venv\\Scripts\\python.exe -m pip install -r "
            "requirements.txt (serveur sans Internet : étapes 1 et 2 du guide de déploiement).")


# ═══════════════ Réglages changés dans la page d'admin (sans déploiement) ═══════════════
# La page d'admin les écrit dans un petit fichier du dossier des images ([evenements] dossier_images), hors du dépôt
# Git : un déploiement ne les écrase pas. Le tableau de bord les relit à chaque affichage complet et les contrôle
# un par un : une valeur absente ou refusée laisse celle de parametres.toml.
FICHIER_REGLAGES_TDB = "reglages_tableau_de_bord.json"
TAILLE_MAX_REGLAGES = 300_000  # octets : des réglages et un historique court, rien de plus
_IMAGE_REGLAGE = re.compile(r"(?:logo_rouge|logo_clair)_[0-9a-f]{16}\.png|banniere_[0-9a-f]{16}\.(?:png|jpg)")
CODE_EVENEMENT = re.compile(r"[A-Za-z0-9_-]{1,30}")  # code_evenement de ref_evenements (la page d'admin fait A-Z, 0-9, _)
REAFFICHES_MAX = 3  # onglets d'événements terminés gardés au menu : au-delà, le menu ne tient plus sur un petit écran


@dataclass(frozen=True)
class Reglage:
    """Réglage que la page d'admin peut changer : il remplace la valeur de parametres.toml."""
    cle: str            # nom dans le fichier JSON
    attribut: str       # attribut de Parametres
    libelle: str        # nom affiché (page d'admin, historique)
    sorte: str          # "oui_non", "nombre", "choix", "horaires", "image" ou "codes" (codes d'événements)
    mini: int = 0
    maxi: int = 0
    unite: str = ""
    choix: tuple = ()   # sorte "choix" : (valeur, libellé) permis


REGLAGES_TDB = {r.cle: r for r in (
    Reglage("logo_fond_rouge", "logo_fond_rouge", "Logo sur le bordeaux", "choix",
            choix=(("couleurs", "en couleurs, sur une carte blanche"), ("blanc", "blanc"))),
    Reglage("logo_rouge", "logo_rouge", "Logo pour les fonds rouges", "image"),
    Reglage("logo_clair", "logo_clair", "Logo pour les fonds clairs", "image"),
    Reglage("banniere", "banniere", "Bannière de l'en-tête", "image"),
    Reglage("page_suivi", "page_suivi", "Page « Suivi des trains »", "oui_non"),
    Reglage("page_charge", "page_charge", "Page « Serpent de charge »", "oui_non"),
    Reglage("page_tv_menu", "page_tv_menu", "« Écran TV » dans le menu", "oui_non"),
    Reglage("page_comparaison", "page_comparaison", "Page « Comparaison des événements »", "oui_non"),
    Reglage("onglet_evenement", "evt_afficher", "Onglet de l'événement", "oui_non"),
    Reglage("evenements_reaffiches", "evt_reaffiches", "Onglets d'événements terminés", "codes", 0, REAFFICHES_MAX),
    Reglage("evenement_jours_avant", "evt_jours_avant", "Onglet de l'événement : jours avant le début", "nombre", 0, 60, "j"),
    Reglage("evenement_jours_apres", "evt_jours_apres", "Onglet de l'événement : jours après la fin", "nombre", 0, 60, "j"),
    Reglage("rafraichissement_secondes", "rafraichissement_secondes", "Rafraîchissement automatique", "nombre", 15, 600, "s"),
    Reglage("alerte_retard_minutes", "alerte_retard_minutes", "Alerte « données en retard »", "nombre", 5, 240, "min"),
    Reglage("semaines_reference", "semaines_reference", "Semaines de référence", "nombre", 1, 12, "sem."),
    Reglage("horaires_normaux", "horaires_normaux", "Horaires de service", "horaires"),
    Reglage("parc_rames", "parc_rames", "Rames disponibles", "nombre", 1, 200),
    Reglage("capacite_rame", "capacite_rame", "Places par rame", "nombre", 1, 5000),
)}
JOURS_SEMAINE = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")


def controler_reglage(cle: str, valeur):
    """Valeur d'un réglage de la page d'admin, contrôlée ; ErreurParametres si elle est refusée. Sert à la page
    d'admin avant d'écrire et au tableau de bord en relisant : rien n'est pris sans contrôle."""
    r = REGLAGES_TDB.get(cle)
    if r is None:
        raise ErreurParametres(f"réglage inconnu « {cle} »")
    if r.sorte == "oui_non":
        if not isinstance(valeur, bool):
            raise ErreurParametres(f"{r.libelle} : oui ou non attendu")
        return valeur
    if r.sorte == "nombre":
        if type(valeur) is not int or not r.mini <= valeur <= r.maxi:
            raise ErreurParametres(f"{r.libelle} : nombre entier de {r.mini} à {r.maxi} attendu")
        return valeur
    if r.sorte == "choix":
        if valeur not in dict(r.choix):
            raise ErreurParametres(f"{r.libelle} : " + " ou ".join(f"« {v} »" for v, _ in r.choix) + " attendu")
        return valeur
    if r.sorte == "horaires":
        paires = [list(x) if isinstance(x, tuple) else x for x in valeur] if isinstance(valeur, (list, tuple)) else valeur
        return _plages_horaires(paires, r.libelle)
    if r.sorte == "codes":
        if (not isinstance(valeur, (list, tuple)) or len(valeur) > r.maxi or len(set(valeur)) != len(valeur)
                or not all(isinstance(c, str) and CODE_EVENEMENT.fullmatch(c) for c in valeur)):
            raise ErreurParametres(f"{r.libelle} : liste de {r.maxi} codes d'événements au plus attendue")
        return list(valeur)
    if not (isinstance(valeur, str) and _IMAGE_REGLAGE.fullmatch(valeur) and valeur.startswith(cle + "_")):
        raise ErreurParametres(f"{r.libelle} : nom de fichier « {str(valeur)[:80]} » refusé")
    return valeur


def heure_affichee(h: int) -> str:
    return f"{h % 24:02d}h" + (" (minuit)" if h == 24 else "")


def texte_reglage(cle: str, valeur) -> str:
    """Valeur d'un réglage, en clair (page d'admin, historique, vérification)."""
    r = REGLAGES_TDB[cle]
    if r.sorte == "oui_non":
        if r.cle.startswith(("page_", "onglet_")):
            return "affiché" if valeur else "masqué"
        return "oui" if valeur else "non"
    if r.sorte == "nombre":
        return f"{valeur} {r.unite}".strip()
    if r.sorte == "choix":
        return dict(r.choix).get(valeur, str(valeur))
    if r.sorte == "horaires":
        return " · ".join(f"{j[:3]}. {heure_affichee(o)}–{heure_affichee(f)}" for j, (o, f) in zip(JOURS_SEMAINE, valeur))
    if r.sorte == "codes":
        return ", ".join(valeur) if valeur else "aucun"
    return valeur or "celle du projet"


def _image_presente(dossier: Path, nom: str) -> bool:
    """Fichier bien rangé dans le dossier des images (un lien qui mènerait ailleurs est refusé)."""
    try:
        d = dossier.resolve()
        c = (d / nom).resolve()
        return c.parent == d and c.is_file()
    except OSError:
        return False


def lire_reglages_tdb(p: Parametres) -> tuple[dict, int, list[str]]:
    """Réglages enregistrés par la page d'admin : (valeurs contrôlées, version, avertissements).
    Fichier absent : ({}, 0, []) et parametres.toml s'applique seul. Une valeur refusée est ignorée, avec un
    avertissement : le tableau de bord garde celle de parametres.toml et ne s'arrête jamais pour ça."""
    dossier = p.dossier_images_serveur
    if dossier is None:
        return {}, 0, []
    chemin = dossier / FICHIER_REGLAGES_TDB
    try:
        if not chemin.is_file():
            return {}, 0, []
        if chemin.stat().st_size > TAILLE_MAX_REGLAGES:
            return {}, 0, [f"{FICHIER_REGLAGES_TDB} : fichier trop gros, ignoré (valeurs de parametres.toml)"]
        d = json.loads(chemin.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {}, 0, [f"{FICHIER_REGLAGES_TDB} illisible, ignoré (valeurs de parametres.toml) : {e}"]
    if not isinstance(d, dict) or not isinstance(d.get("valeurs"), dict):
        return {}, 0, [f"{FICHIER_REGLAGES_TDB} : contenu inattendu, ignoré (valeurs de parametres.toml)"]
    version = d["version"] if type(d.get("version")) is int else 0
    valeurs, avertissements = {}, []
    for cle, v in d["valeurs"].items():
        try:
            v = controler_reglage(str(cle), v)
            if REGLAGES_TDB[cle].sorte == "image" and not _image_presente(dossier, v):
                raise ErreurParametres(f"{REGLAGES_TDB[cle].libelle} : fichier {v} absent du dossier des images")
        except ErreurParametres as e:
            avertissements.append(f"{FICHIER_REGLAGES_TDB} : {e} ; valeur ignorée")
            continue
        valeurs[cle] = v
    return valeurs, version, avertissements


def appliquer_reglages_tdb(p: Parametres, valeurs: dict) -> Parametres:
    for cle, v in valeurs.items():
        setattr(p, REGLAGES_TDB[cle].attribut, v)
    return p


def jeton_reglages_tdb(p: Parametres) -> str:
    """Repère qui change à chaque enregistrement (date et taille du fichier). Le tableau de bord le compare à
    chaque rafraîchissement : dès qu'un réglage change, il se refait en entier, écrans TV compris."""
    dossier = p.dossier_images_serveur
    if dossier is None:
        return ""
    try:
        s = (dossier / FICHIER_REGLAGES_TDB).stat()
    except OSError:
        return ""
    return f"{s.st_mtime_ns}-{s.st_size}"


def charger_parametres(identifiants: bool = True, reglages_tdb: bool = True) -> Parametres:
    """Lit parametres.toml (et les identifiants en mode réel). Lève ErreurParametres avec un message clair.
    identifiants=False : sans lire .streamlit/secrets.toml (page d'admin, qui a ses propres identifiants).
    reglages_tdb=False : valeurs de parametres.toml seules, sans celles de la page d'admin."""
    p = Parametres()
    if not FICHIER_PARAMETRES.exists():
        p.avertissements.append("parametres.toml introuvable : l'application tourne en mode démonstration.")
        return p
    try:
        d = _lire_toml(lire_texte(FICHIER_PARAMETRES))
    except Exception as e:  # erreur de syntaxe TOML
        raise ErreurParametres(f"parametres.toml n'est pas lisible : {e}") from e
    p.origine = "parametres.toml"

    app = d.get("application", {})
    p.mode = str(app.get("mode", p.mode)).strip().lower().replace("é", "e")
    if p.mode not in MODES:
        raise ErreurParametres(f"parametres.toml, [application] mode = « {app.get('mode')} » : valeurs possibles « reel » ou « demo ».")
    p.afficher_pages_simulees = bool(app.get("afficher_pages_simulees", p.afficher_pages_simulees))
    if "afficher_pages_simulees" in app:
        p.page_suivi = p.page_charge = p.afficher_pages_simulees
    p.rafraichissement_secondes = max(15, int(app.get("rafraichissement_secondes", p.rafraichissement_secondes)))
    p.alerte_retard_minutes = max(5, int(app.get("alerte_retard_minutes", p.alerte_retard_minutes)))
    p.decalage_utc_heures = float(app.get("decalage_utc_heures", p.decalage_utc_heures))

    p.semaines_reference = min(12, max(1, int(d.get("historique", {}).get("semaines_reference", p.semaines_reference))))

    hor = d.get("horaires", {})
    if "normaux" in hor:
        p.horaires_normaux = _plages_horaires(hor["normaux"], "parametres.toml, [horaires] normaux")

    evt = d.get("evenements", {})
    p.evt_afficher = bool(evt.get("afficher", p.evt_afficher))
    for cle in ("jours_avant", "jours_apres"):
        if cle in evt:
            v = evt[cle]
            if not (type(v) is int and 0 <= v <= 60):
                raise ErreurParametres(f"parametres.toml, [evenements] {cle} : écrire un nombre de jours entre 0 et 60, par exemple 7.")
            setattr(p, f"evt_{cle}", v)
    if "connexion" in evt:
        c = str(evt["connexion"]).strip().lower().replace("é", "e")
        if c not in ("validations", "previsions"):
            raise ErreurParametres('parametres.toml, [evenements] connexion : valeurs possibles « validations » ou « previsions ».')
        p.evt_connexion = c
    if "dossier_images" in evt:
        if not isinstance(evt["dossier_images"], str):
            raise ErreurParametres('parametres.toml, [evenements] dossier_images : écrire un chemin entre guillemets, '
                                   'par exemple "/var/lib/frequentation-gares/evenements" (ou "" pour aucun).')
        p.evt_dossier_images = evt["dossier_images"].strip()
    if "joj" in d:
        p.avertissements.append("parametres.toml : la section [joj] n'est plus lue. Les événements (JOJ compris) viennent "
                                "de la table ref_evenements ; supprimer la section [joj] et ajouter [evenements].")

    ex = d.get("exploitation", {})
    p.parc_rames = max(1, int(ex.get("parc_rames", p.parc_rames)))
    p.capacite_rame = max(1, int(ex.get("capacite_rame", p.capacite_rame)))
    p.retard_simule_max = min(30, max(0, int(ex.get("retard_simule_max", p.retard_simule_max))))

    for nom, gares in d.get("zones", {}).items():
        if not (isinstance(gares, list) and gares and all(isinstance(g, str) for g in gares)):
            raise ErreurParametres(f"parametres.toml, [zones] « {nom} » : écrire une liste de noms de gares, "
                                   'par exemple "Zone Dakar" = ["Dakar", "Colobane"].')
        p.zones[str(nom)] = [g.strip() for g in gares]

    p.lecture_non_bloquante = bool(d.get("base", {}).get("lecture_non_bloquante", p.lecture_non_bloquante))
    p.afficher_details_erreurs = bool(d.get("securite", {}).get("afficher_details_erreurs", p.afficher_details_erreurs))

    if reglages_tdb:  # réglages de la page d'admin, par-dessus parametres.toml
        p.reglages_jeton = jeton_reglages_tdb(p)  # pris avant la lecture : un enregistrement pendant celle-ci sera vu ensuite
        p.reglages_tdb, p.reglages_version, avertissements = lire_reglages_tdb(p)
        appliquer_reglages_tdb(p, p.reglages_tdb)
        p.avertissements.extend(avertissements)

    if p.mode == "reel" and identifiants:
        if not FICHIER_SECRETS.exists():
            raise ErreurParametres("Mode réel : le fichier .streamlit/secrets.toml est introuvable. "
                                   "Copier .streamlit/secrets.toml.exemple sous ce nom et y saisir les identifiants SQL Server.")
        try:
            s = _lire_toml(lire_texte(FICHIER_SECRETS))
        except Exception as e:
            raise ErreurParametres(f".streamlit/secrets.toml n'est pas lisible : {e}") from e
        if "sqlserver" not in s:
            raise ErreurParametres(".streamlit/secrets.toml : la section [sqlserver] est absente.")
        p.connexion = dict(s["sqlserver"])
        if "sqlserver_previsions" not in s:
            raise ErreurParametres(
                "Mode réel : la section [sqlserver_previsions] est absente de .streamlit/secrets.toml. "
                "Elle doit contenir les identifiants du serveur qui héberge la table de prévisions.")
        p.connexion_previsions = dict(s["sqlserver_previsions"])
        # Si le GTFS est dans la base principale, la section dédiée est facultative.
        p.connexion_gtfs = dict(s.get("sqlserver_gtfs", s["sqlserver"]))
    return p


# ── Contrôle des requêtes fournies par l'utilisateur ──
def sans_commentaires(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    return re.sub(r"--[^\n]*", " ", sql)


INTERDITS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|DROP|ALTER|CREATE|TRUNCATE|EXEC|EXECUTE|GRANT|REVOKE|DENY|BACKUP|RESTORE|"
    r"SHUTDOWN|RECONFIGURE|BULK|INTO|OPENROWSET|OPENDATASOURCE|OPENQUERY|xp_\w+|sp_\w+)\b", re.I)


def verifier_lecture_seule(code: str, fichier: str) -> None:
    """Sécurité : les requêtes du dossier sql/ ne doivent que LIRE. Toute instruction d'écriture ou
    d'exécution (INSERT, UPDATE, DELETE, EXEC, SELECT … INTO, xp_…) est refusée avant l'envoi."""
    m = INTERDITS.search(sans_commentaires(code))
    if m:
        raise ErreurParametres(f"{fichier} contient « {m.group(0)} » : seules les lectures (SELECT) sont autorisées.")


def nettoyer_requete(sql: str, fichier: str) -> str:
    """Retire les commentaires, les lignes GO et les « ; » de fin. Refuse le caractère « ? »,
    réservé aux paramètres que l'application envoie à SQL Server."""
    lignes = [l for l in sans_commentaires(sql).splitlines() if l.strip().upper() != "GO"]
    code = "\n".join(l.rstrip() for l in lignes if l.strip()).strip()
    while code.endswith(";"):
        code = code[:-1].rstrip()
    if not code:
        raise ErreurParametres(f"{fichier} est vide.")
    if "?" in code:
        raise ErreurParametres(f"{fichier} contient le caractère « ? » : le retirer (il est réservé aux paramètres de l'application).")
    verifier_lecture_seule(code, fichier)
    return code


def preparer_sous_requete(sql: str, fichier: str) -> str:
    """Prépare une requête destinée à être utilisée comme sous-requête (FROM ( … ) AS s)."""
    code = nettoyer_requete(sql, fichier)
    if re.match(r"\s*WITH\b", code, flags=re.I):
        raise ErreurParametres(f"{fichier} commence par WITH : écrire une seule instruction SELECT "
                               "(ou créer une vue et faire SELECT … FROM la_vue).")
    if re.search(r"\bORDER\s+BY\b", code, flags=re.I) and not re.search(r"\b(TOP|OFFSET)\b", code, flags=re.I):
        raise ErreurParametres(f"{fichier} contient ORDER BY : le retirer, la requête est utilisée comme sous-requête.")
    if ";" in code:
        raise ErreurParametres(f"{fichier} contient plusieurs instructions (« ; ») : n'en garder qu'une, un SELECT.")
    return code