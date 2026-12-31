"""
Administration du tableau de bord « Fréquentation des gares ».

Ajouter, modifier ou masquer les événements de la table ref_evenements sans passer par SSMS :
bannière, onglet et horaires du tableau de bord, effet sur la prévision.
Changer aussi des réglages du tableau de bord sans déploiement (page « Réglages du tableau de bord ») :
logo, bannière, pages du menu, horaires de service, alertes… Ils sont rangés dans
reglages_tableau_de_bord.json, dans le dossier des images, et remplacent ceux de parametres.toml.

C'est un service à part. Le tableau de bord public reste en lecture seule ; cette page a :
  - son propre compte SQL : tdb_evenements, qui peut lire, ajouter et modifier, jamais supprimer
    (masquer suffit ; outils/table_ref_evenements.sql lui donne ces droits) ;
  - un mot de passe, gardé sous forme d'empreinte : 5 essais manqués bloquent l'accès 15 minutes,
    et la session se ferme après 30 minutes sans activité ;
  - un seul endroit où écrire sur le disque : le dossier des images ([evenements] dossier_images de
    parametres.toml) : des images qu'elle a elle-même ré-encodées, et le fichier des réglages.
Chaque modification d'événement est notée dans dbo.ref_evenements_journal (qui, quand, quoi) ; chaque
changement de réglage, dans l'historique du fichier des réglages.

Lancement (le service frequentation-gares-admin le fait : scripts_linux/4_demarrage_automatique.sh admin)
    streamlit run admin_evenements.py
Essai sous Windows, avec l'environnement .venv du projet : « 3_lancer.bat admin » du dossier scripts (port 8502).
Identifiants : fichier .streamlit/secrets.toml du dossier d'où le service est lancé, sections [admin.comptes]
et [sqlserver_admin] (ou le fichier désigné par la variable FREQ_ADMIN_SECRETS). Ce ne sont pas ceux du
tableau de bord : le tableau de bord n'a jamais le compte d'écriture.

    python admin_evenements.py --empreinte    crée l'empreinte d'un mot de passe, à coller dans [admin.comptes]
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import secrets as jetons
import sys
import tempfile
import threading
import time
import unicodedata
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pandas as pd

from donnees import _NOM_FICHIER, ErreurDonnees, _message, image_evenement
from parametres import (CODE_EVENEMENT, DOSSIER, FICHIER_REGLAGES_TDB, FICHIERS_SQL, JOURS_SEMAINE, REAFFICHES_MAX, REGLAGES_TDB,
                        ErreurParametres,
                        Parametres, VERSION_PROJET, _lire_toml, appliquer_reglages_tdb, chaine_connexion_sql,
                        charger_parametres, controler_reglage, heure_affichee, lire_reglages_tdb, lire_texte,
                        nettoyer_requete, probleme_version_streamlit, texte_reglage)

try:
    import streamlit as st
except ImportError:  # commande --empreinte et essais sans Streamlit
    st = None

TABLE = "dbo.ref_evenements"
TABLE_JOURNAL = "dbo.ref_evenements_journal"
COMPTE_LECTURE = "tdb_lecture"  # compte du tableau de bord : lecture seule, toute écriture lui est refusée
LOGO_BLANC = DOSSIER / "assets" / "logo_senter_blanc.png"   # logo blanc, fond transparent : posé sur le bordeaux
LOGO_COULEURS = DOSSIER / "assets" / "logo_senter.png"      # en couleurs, fond transparent : posé sur un fond clair
LARGEUR_BARRE = 200  # largeur de départ de la barre latérale, en px (Streamlit accepte 200 à 600) : 200 laisse le
                     # plus de place au tableau ; chacun peut l'élargir en tirant son bord droit
COOKIE_SESSION = "tdb_admin_session"  # jeton de session : un rechargement de la page garde la connexion
FERMETURE_MAX = 30  # fin de service au plus tard : 30 = 06h le lendemain (24 = minuit, 26 = 02h le lendemain)
APPLICATION = "Administration des evenements"  # nom vu par SQL Server (colonne « outil » du journal)

CATEGORIES = {"sport": "Sport", "culture": "Culture", "religieux": "Religieux", "autre": "Autre"}
# Mêmes règles que le pipeline de prévision (forecast/forecaster.py) :
CATEGORIES_SANS_PREVISION = ("religieux",)  # fêtes religieuses : déjà apprises comme jours fériés
CATEGORIES_SANS_FAMILLE = ("", "autre")     # « autre » ne forme pas une famille d'événements comparables
FAMILLES_COURANTES = ("match", "concert")
LONGUEUR = {"code": 30, "libelle": 80, "court": 20, "gares": 400, "famille": 30}
EFFET_MIN, EFFET_MAX = -90, 400  # en %, soit un coefficient de 0,10 à 5,00 (contrôle de la table : ]0 ; 5])
JOURS_MAX = 366

# Images : ce que la page accepte, et la taille à laquelle elle les ramène (deux fois l'affichage, pour
# les écrans fins). Tout fichier est relu et ré-encodé : métadonnées et contenu caché ne passent pas.
TAILLE_MAX_ENVOI = 5_000_000  # octets
PIXELS_MAX = 40_000_000
FORMATS_ACCEPTES = ("PNG", "JPEG", "WEBP")
DIMENSIONS_MAX = {"banniere": (1640, 440), "embleme": (340, 480), "logo": (1200, 480)}
LARGEUR_CONSEILLEE = {"banniere": 820, "embleme": 170, "logo": 600}
NOMS_IMAGES = {"banniere": "Bannière", "embleme": "Emblème", "logo": "Logo"}
HISTORIQUE_MAX = 200  # changements de réglages gardés dans le fichier des réglages

# Connexion
ITERATIONS = 600_000      # PBKDF2-SHA256 : chaque essai coûte du calcul, ce qui freine les essais en série
ITERATIONS_MIN = 100_000  # une empreinte plus faible est refusée
ESSAIS_MAX, BLOCAGE_MINUTES, SESSION_MINUTES = 5, 15, 30
FACTEUR_GLOBAL = 4        # au-delà de 4 × 5 échecs, toutes adresses confondues, l'accès attend aussi

MOIS = ("janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc.")
BORDEAUX = "#7D142F"

JOURNAL = logging.getLogger("admin_evenements")
if not JOURNAL.handlers:  # le script est relu à chaque action : un seul gestionnaire
    _sortie = logging.StreamHandler(sys.stderr)
    _sortie.setFormatter(logging.Formatter("%(asctime)s %(levelname)s admin_evenements : %(message)s"))
    JOURNAL.addHandler(_sortie)
    JOURNAL.setLevel(logging.INFO)
    JOURNAL.propagate = False


# ═══════════════════════════════ Mots de passe ═══════════════════════════════
_EMPREINTE = re.compile(r"pbkdf2_sha256\$(\d{5,7})\$([A-Za-z0-9+/]{20,}={0,2})\$([A-Za-z0-9+/]{40,}={0,2})")


def empreinte_mot_de_passe(mot_de_passe: str, iterations: int = ITERATIONS) -> str:
    """Empreinte PBKDF2-SHA256 salée : seule elle est gardée, jamais le mot de passe."""
    sel = jetons.token_bytes(16)
    cle = hashlib.pbkdf2_hmac("sha256", mot_de_passe.encode("utf-8"), sel, iterations)
    return f"pbkdf2_sha256${iterations}${base64.b64encode(sel).decode()}${base64.b64encode(cle).decode()}"


def empreinte_valide(empreinte: str) -> bool:
    m = _EMPREINTE.fullmatch(str(empreinte or ""))
    return bool(m) and int(m[1]) >= ITERATIONS_MIN


def verifier_mot_de_passe(mot_de_passe: str, empreinte: str) -> bool:
    """Compare en temps constant. Une empreinte illisible ne laisse jamais entrer."""
    m = _EMPREINTE.fullmatch(str(empreinte or ""))
    if not m or int(m[1]) < ITERATIONS_MIN:
        return False
    obtenu = hashlib.pbkdf2_hmac("sha256", mot_de_passe.encode("utf-8"), base64.b64decode(m[2]), int(m[1]))
    return hmac.compare_digest(obtenu, base64.b64decode(m[3]))


_EMPREINTE_LEURRE = None


def verifier_compte(comptes: dict, compte: str, mot_de_passe: str) -> bool:
    """Vrai si le compte existe et que le mot de passe est le bon. Un compte inconnu coûte le même calcul
    qu'un compte connu : la durée de la réponse ne dit pas quels comptes existent."""
    global _EMPREINTE_LEURRE
    empreinte = comptes.get(compte)
    if empreinte is None:
        _EMPREINTE_LEURRE = _EMPREINTE_LEURRE or empreinte_mot_de_passe(jetons.token_hex(8))
        verifier_mot_de_passe(mot_de_passe, _EMPREINTE_LEURRE)
        return False
    return verifier_mot_de_passe(mot_de_passe, empreinte)


class Verrou:
    """Essais de connexion manqués. Après `essais_max` échecs en `blocage` minutes, l'adresse attend la fin
    du délai ; au-delà de FACTEUR_GLOBAL fois plus d'échecs, toutes adresses confondues, tout le monde attend
    (essais répartis sur plusieurs postes). Partagé par toutes les sessions du service."""

    TOUS = "*"

    def __init__(self, essais_max: int = ESSAIS_MAX, blocage_minutes: int = BLOCAGE_MINUTES):
        self.essais_max, self.duree = essais_max, blocage_minutes * 60
        self._echecs: dict[str, list[float]] = {}
        self._verrou = threading.Lock()

    def _recents(self, cle: str, maintenant: float) -> list[float]:
        liste = [t for t in self._echecs.get(cle, []) if maintenant - t < self.duree]
        self._echecs[cle] = liste
        return liste

    def attente(self, cle: str, maintenant: float | None = None) -> int:
        """Secondes à attendre avant un nouvel essai depuis cette adresse (0 : essai permis)."""
        maintenant = time.time() if maintenant is None else maintenant
        with self._verrou:
            attente = 0.0
            for k, limite in ((cle, self.essais_max), (self.TOUS, self.essais_max * FACTEUR_GLOBAL)):
                recents = self._recents(k, maintenant)
                if len(recents) >= limite:
                    attente = max(attente, recents[-limite] + self.duree - maintenant)
            return int(attente + 0.999)

    def echec(self, cle: str, maintenant: float | None = None) -> int:
        """Note un échec ; renvoie le nombre d'essais qui restent à cette adresse avant le blocage."""
        maintenant = time.time() if maintenant is None else maintenant
        with self._verrou:
            for k in (cle, self.TOUS):
                self._recents(k, maintenant).append(maintenant)
            return max(0, self.essais_max - len(self._echecs[cle]))

    def reussite(self, cle: str) -> None:
        with self._verrou:
            self._echecs.pop(cle, None)


class Sessions:
    """Sessions ouvertes de la page d'admin, gardées par le service. Le navigateur ne garde qu'un jeton aléatoire
    (cookie) : recharger la page retrouve la session, depuis le même poste, tant qu'elle est active. Ni le compte
    ni le mot de passe ne sont dans le cookie ; un redémarrage du service ferme toutes les sessions."""

    def __init__(self):
        self._sessions: dict[str, dict] = {}
        self._verrou = threading.Lock()

    def ouvrir(self, compte: str, adresse: str) -> str:
        jeton = jetons.token_urlsafe(32)  # 256 bits aléatoires
        with self._verrou:
            self._sessions[jeton] = {"compte": compte, "adresse": adresse, "activite": time.time()}
        return jeton

    def retrouver(self, jeton: str, adresse: str, duree_s: float, maintenant: float | None = None) -> str | None:
        """Compte de la session de ce jeton, si elle est encore active et ouverte depuis la même adresse."""
        maintenant = time.time() if maintenant is None else maintenant
        with self._verrou:
            for j in [j for j, s in self._sessions.items() if maintenant - s["activite"] > duree_s]:
                del self._sessions[j]  # sessions expirées
            s = self._sessions.get(jeton or "")
            if s is None or s["adresse"] != adresse:
                return None
            s["activite"] = maintenant
            return s["compte"]

    def toucher(self, jeton: str | None) -> None:
        with self._verrou:
            if jeton in self._sessions:
                self._sessions[jeton]["activite"] = time.time()

    def fermer(self, jeton: str | None) -> None:
        with self._verrou:
            self._sessions.pop(jeton or "", None)


# ═══════════════════════════════ Réglages ═══════════════════════════════
@dataclass
class ReglagesAdmin:
    comptes: dict                 # nom du compte → empreinte du mot de passe
    connexion: dict               # [sqlserver_admin]
    fichier: Path
    essais_max: int = ESSAIS_MAX
    blocage_minutes: int = BLOCAGE_MINUTES
    session_minutes: int = SESSION_MINUTES


def fichier_reglages_admin() -> Path:
    """Identifiants de la page d'admin : variable FREQ_ADMIN_SECRETS, sinon .streamlit/secrets.toml du dossier
    d'où le service est lancé (comme Streamlit lui-même)."""
    return Path(os.environ.get("FREQ_ADMIN_SECRETS") or Path.cwd() / ".streamlit" / "secrets.toml")


def lire_reglages_admin(chemin: Path | None = None) -> ReglagesAdmin:
    chemin = Path(chemin or fichier_reglages_admin())
    if not chemin.is_file():
        raise ErreurParametres(f"Fichier d'identifiants introuvable : {chemin}. Le créer avec les sections [admin.comptes] "
                               "et [sqlserver_admin] (scripts_linux/4_demarrage_automatique.sh admin en pose un modèle).")
    try:
        d = _lire_toml(lire_texte(chemin))
    except PermissionError as e:
        raise ErreurParametres(f"{chemin} : lecture refusée au compte du service (droits du fichier).") from e
    except Exception as e:
        raise ErreurParametres(f"{chemin} n'est pas lisible : {e}") from e
    admin = d.get("admin", {})
    comptes = admin.get("comptes", {}) if isinstance(admin, dict) else {}
    if not isinstance(comptes, dict) or not comptes:
        raise ErreurParametres(f"{chemin} : section [admin.comptes] absente ou vide. Y écrire une ligne "
                               "admin = '<empreinte>', l'empreinte étant donnée par : python admin_evenements.py --empreinte")
    for nom, empreinte in comptes.items():
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", str(nom)):
            raise ErreurParametres(f"{chemin}, [admin.comptes] : nom de compte « {nom} » refusé (lettres sans accent, "
                                   "chiffres, « . », « _ », « - »).")
        if not empreinte_valide(empreinte):
            raise ErreurParametres(f"{chemin}, [admin.comptes] {nom} : ce n'est pas une empreinte valable. Jamais de mot "
                                   "de passe en clair ici : coller la ligne donnée par python admin_evenements.py --empreinte")
    connexion = d.get("sqlserver_admin")
    if not isinstance(connexion, dict):
        raise ErreurParametres(f"{chemin} : section [sqlserver_admin] absente (compte SQL tdb_evenements de la page d'admin).")
    chaine_connexion_sql(connexion, f"{chemin} (section [sqlserver_admin])", APPLICATION, lecture_seule=False)
    r = ReglagesAdmin(comptes={str(k): str(v) for k, v in comptes.items()}, connexion=dict(connexion), fichier=chemin)
    for cle, (mini, maxi) in (("essais_max", (1, 20)), ("blocage_minutes", (1, 1440)), ("session_minutes", (5, 480))):
        if cle in admin:
            v = admin[cle]
            if not (type(v) is int and mini <= v <= maxi):
                raise ErreurParametres(f"{chemin}, [admin] {cle} : un nombre entier entre {mini} et {maxi}.")
            setattr(r, cle, v)
    return r


# ═══════════════════════════════ Saisie et contrôles ═══════════════════════════════
@dataclass
class Saisie:
    libelle: str = ""
    libelle_court: str = ""
    categorie: str = "autre"
    debut: date | None = None
    fin: date | None = None
    gares: list = field(default_factory=list)
    horaires_speciaux: bool = False
    ouverture: int | None = None
    fermeture: int | None = None
    objectif: int | None = None
    prevision: bool | None = None  # None : auto (oui, sauf fête religieuse)
    famille: str = ""
    effet_validations: int | None = None  # en %
    effet_ventes: int | None = None


@dataclass
class Controle:
    niveau: str        # ok, info, attention, erreur
    titre: str
    detail: str = ""
    bloquant: bool = False


def sans_accents(texte: str) -> str:
    texte = str(texte).replace("œ", "oe").replace("Œ", "OE").replace("æ", "ae").replace("Æ", "AE").replace("ß", "ss")
    return "".join(c for c in unicodedata.normalize("NFKD", texte) if not unicodedata.combining(c))


def code_evenement(libelle: str, debut: date | None) -> str:
    """Identifiant de la table (30 caractères au plus) : le nom en majuscules sans accent, puis la date.
    Concert à Dakar Arena, 20/02/2027 → CONCERT_A_DAKAR_ARENA_20270220."""
    suffixe = debut.strftime("%Y%m%d") if debut else "AAAAMMJJ"
    base = re.sub(r"[^A-Z0-9]+", "_", sans_accents(libelle).upper()).strip("_") or "EVENEMENT"
    return f"{base[:LONGUEUR['code'] - len(suffixe) - 1].rstrip('_')}_{suffixe}"


def normaliser_famille(texte) -> str:
    """Famille d'événements comme le pipeline la compare : minuscules, sans accent ni espace en trop."""
    return re.sub(r"\s+", " ", sans_accents(str(texte or "")).strip().lower())[:LONGUEUR["famille"]].strip()


def famille_de(famille, categorie) -> str:
    """Famille retenue par le pipeline : celle saisie, sinon la catégorie (sauf « autre »)."""
    f = normaliser_famille(famille)
    if f:
        return f
    c = str(categorie or "").strip().lower()
    return "" if c in CATEGORIES_SANS_FAMILLE else c


def pris_en_compte(prevision, categorie) -> bool:
    """L'événement entre-t-il dans la prévision ? Vide (auto) : oui, sauf fête religieuse."""
    if prevision is None or (not isinstance(prevision, bool) and pd.isna(prevision)):
        return str(categorie or "").strip().lower() not in CATEGORIES_SANS_PREVISION
    return bool(prevision)


def coefficient(effet: int | None) -> Decimal | None:
    """+12 % → 1.12 ; vide → vide (effet mesuré)."""
    if effet is None:
        return None
    return (Decimal(1) + Decimal(int(effet)) / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def effet(coef) -> int | None:
    """1.12 → +12 % (l'inverse de coefficient)."""
    if coef is None or (not isinstance(coef, Decimal) and pd.isna(coef)):
        return None
    return int((Decimal(str(coef)) - 1) * 100)


def date_fr(d: date) -> str:
    return f"{'1er' if d.day == 1 else d.day} {MOIS[d.month - 1]} {d.year}"


def periode_fr(debut: date, fin: date) -> str:
    if debut == fin:
        return date_fr(debut)
    j1 = "1er" if debut.day == 1 else str(debut.day)
    if (debut.year, debut.month) == (fin.year, fin.month):
        return f"{j1} → {fin.day} {MOIS[fin.month - 1]} {fin.year}"
    if debut.year == fin.year:
        return f"{j1} {MOIS[debut.month - 1]} → {date_fr(fin)}"
    return f"{date_fr(debut)} → {date_fr(fin)}"


def jours(debut: date, fin: date) -> str:
    n = (fin - debut).days + 1
    return f"{n} jour" + ("s" if n > 1 else "")


def heure_fr(h) -> str:
    """5 → 05h ; 24 → 00h ; 26 → 02h (lendemain) : après minuit, le service continue la nuit suivante."""
    h = int(h)
    if h > 24:
        return f"{h - 24:02d}h (lendemain)"
    return "00h" if h == 24 else f"{h:02d}h"


def heure_fin_fr(h) -> str:
    """Libellé de la liste « Fin de service » du formulaire."""
    h = int(h)
    return "00h (minuit)" if h == 24 else (f"{h - 24:02d}h (le lendemain)" if h > 24 else f"{h:02d}h")


def etat(actif, debut: date, fin: date, aujourd_hui: date) -> str:
    if not actif:
        return "Masqué"
    if aujourd_hui < debut:
        return "À venir"
    return "Terminé" if aujourd_hui > fin else "En cours"


def gares_de(texte) -> list[str]:
    return [g.strip() for g in re.split(r"[;,]", "" if texte is None or (not isinstance(texte, str) and pd.isna(texte))
                                        else str(texte)) if g.strip()]


def _vide(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip()) or (not isinstance(v, (str, bytes)) and pd.isna(v))


def saisie_depuis_ligne(r: dict) -> Saisie:
    """Valeurs d'une ligne de la table, prêtes pour le formulaire."""
    o, f = r.get("heure_ouverture"), r.get("heure_fermeture")
    speciaux = not _vide(o) and not _vide(f)
    prev = r.get("prevision")
    return Saisie(
        libelle=str(r.get("libelle") or ""), libelle_court="" if _vide(r.get("libelle_court")) else str(r["libelle_court"]),
        categorie=str(r.get("categorie") or "autre").strip().lower(), debut=r.get("date_debut"), fin=r.get("date_fin"),
        gares=gares_de(r.get("gares_concernees")), horaires_speciaux=speciaux,
        ouverture=int(o) if speciaux else None, fermeture=int(f) if speciaux else None,
        objectif=None if _vide(r.get("objectif_voyageurs")) else int(r["objectif_voyageurs"]),
        prevision=None if _vide(prev) else bool(prev),
        famille="" if _vide(r.get("type_prevision")) else normaliser_famille(r["type_prevision"]),
        effet_validations=effet(r.get("coefficient_validations")), effet_ventes=effet(r.get("coefficient_ventes")))


def controler(s: Saisie, code: str, autres: list[dict], gares_connues: list[str] | None,
              nouveau: bool = True) -> list[Controle]:
    """Contrôles avant enregistrement, avec les mêmes règles que le pipeline de prévision.
    autres : les autres événements de la table (dicts avec code_evenement, libelle, date_debut, date_fin,
    categorie, prevision, actif)."""
    out = []
    if not s.libelle.strip():
        out.append(Controle("erreur", "Nom à renseigner", "Le nom affiché dans le tableau de bord.", True))
    else:
        out.append(Controle("ok", "Nom et catégorie", f"{s.libelle.strip()} · {CATEGORIES.get(s.categorie, s.categorie)}"))
    if nouveau and any(a.get("code_evenement") == code for a in autres):
        out.append(Controle("erreur", "Identifiant déjà utilisé",
                            f"Un événement porte déjà ce nom à cette date ({code}) : modifiez-le plutôt que d'en créer un second.",
                            True))

    dates_ok = False
    if s.debut is None or s.fin is None:
        out.append(Controle("attention", "Dates à renseigner", "Premier et dernier jour, bornes comprises.", True))
    elif s.fin < s.debut:
        out.append(Controle("erreur", "Dates incohérentes", "Le dernier jour précède le premier.", True))
    elif (s.fin - s.debut).days + 1 > JOURS_MAX:
        out.append(Controle("erreur", "Plus d'un an", "Un événement dure au plus 366 jours : vérifiez les dates.", True))
    else:
        dates_ok = True
        out.append(Controle("ok", "Dates", f"{periode_fr(s.debut, s.fin)} · {jours(s.debut, s.fin)}"))

    if dates_ok:
        moi = pris_en_compte(s.prevision, s.categorie)
        meme_periode = [a for a in autres if a.get("actif") and a.get("code_evenement") != code
                        and a["date_debut"] <= s.fin and a["date_fin"] >= s.debut]
        conflits = [a for a in meme_periode if moi and pris_en_compte(a.get("prevision"), a.get("categorie"))]
        for a in conflits:
            out.append(Controle(
                "erreur", f"Chevauche « {a['libelle']} »",
                f"Du {date_fr(a['date_debut'])} au {date_fr(a['date_fin'])} : un jour ne porte qu'un événement dans la "
                "prévision. Changez les dates, ou mettez « Prise en compte : Non ».", True))
        for a in (a for a in meme_periode if a not in conflits):
            qui = "cet événement n'entre" if not moi else f"« {a['libelle']} » n'entre"
            out.append(Controle("attention", f"Même période que « {a['libelle']} »",
                                f"Accepté : {qui} pas dans la prévision. Le tableau de bord met en avant celui en cours."))
        if not meme_periode:
            out.append(Controle("ok", "Aucun chevauchement", "Avec les événements déjà enregistrés."))

    if s.horaires_speciaux and (s.ouverture is None or s.fermeture is None or s.fermeture <= s.ouverture
                                or s.fermeture > FERMETURE_MAX):
        out.append(Controle("erreur", "Horaires incohérents", "La fin de service doit venir après le premier train, et "
                            "au plus tard à 06h le lendemain.", True))

    if gares_connues is None:
        out.append(Controle("attention", "Liste des gares indisponible",
                            "Sans elle, l'événement concerne tout le réseau. Voir le message en haut de la page."))
    elif not s.gares:
        out.append(Controle("ok", "Tout le réseau", "Aucune gare choisie : l'événement concerne toutes les gares."))
    else:
        inconnues = [g for g in s.gares if g not in gares_connues]
        if inconnues:
            out.append(Controle("attention", "Gare(s) absente(s) de Ref_Gares", ", ".join(inconnues)
                                + " : retirez-la et choisissez-la dans la liste."))
        else:
            out.append(Controle("ok", "Gare reconnue" if len(s.gares) == 1 else "Gares reconnues",
                                f"{', '.join(s.gares)} figure{'nt' if len(s.gares) > 1 else ''} dans Ref_Gares."))
    if len("; ".join(s.gares)) > LONGUEUR["gares"]:
        out.append(Controle("erreur", "Trop de gares", "La liste dépasse 400 caractères : choisissez « tout le réseau ».", True))
    return out


def aide_prevision(s: Saisie, mesures: list[str]) -> str:
    """Ce que la prévision fera de l'événement. mesures : autres événements de la même famille, déjà commencés
    (leur effet a pu être mesuré)."""
    if not pris_en_compte(s.prevision, s.categorie):
        if s.prevision is None:
            return "Auto : une fête religieuse n'entre pas dans la prévision, le modèle l'apprend déjà comme jour férié."
        return "Non : l'événement s'affiche dans le tableau de bord, la prévision l'ignore."
    if s.effet_validations is not None or s.effet_ventes is not None:
        return ("Votre effet attendu sert de point de départ. Le lendemain de chaque journée d'événement, "
                "la mesure le corrige.")
    fam = famille_de(s.famille, s.categorie)
    if not fam:
        return ("Sans famille ni effet saisi, la prévision du jour reste celle d'un jour normal ; "
                "la mesure prend le relais le lendemain.")
    if mesures:
        noms = ", ".join(f"« {n} »" for n in mesures[:3]) + ("…" if len(mesures) > 3 else "")
        return f"La famille « {fam} » compte déjà {noms} : leur effet mesuré sert de point de départ, puis la mesure prend le relais."
    return (f"Premier événement de la famille « {fam} » ici : sans effet saisi, la prévision du jour reste celle d'un "
            "jour normal, sauf si la configuration de la prévision contient déjà des événements passés de cette famille. "
            "Un événement d'un soir n'est mesuré que le lendemain : saisissez un effet attendu si vous en avez une idée.")


# ═══════════════════════════════ Images ═══════════════════════════════
class ErreurImage(Exception):
    """Image refusée : le message dit pourquoi, en clair."""


def preparer_image(brut: bytes, sorte: str) -> tuple[bytes, str, tuple[int, int]]:
    """Vérifie une image envoyée et la ré-encode : (octets, extension, (largeur, hauteur)).
    Seule une vraie image PNG, JPEG ou WebP passe, quel que soit le nom du fichier. Elle est réduite si besoin,
    puis réécrite : PNG si elle a de la transparence (l'emblème toujours), JPEG sinon."""
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError as e:
        raise ErreurImage("le module Pillow n'est pas installé sur le serveur (requirements.txt)") from e
    Image.MAX_IMAGE_PIXELS = PIXELS_MAX  # au-delà, Pillow refuse de décoder (bombe de décompression)
    if not brut:
        raise ErreurImage("le fichier est vide")
    if len(brut) > TAILLE_MAX_ENVOI:
        raise ErreurImage(f"fichier de plus de {TAILLE_MAX_ENVOI // 1_000_000} Mo")
    try:
        with Image.open(io.BytesIO(brut)) as im:
            if im.format not in FORMATS_ACCEPTES:
                raise ErreurImage(f"format {im.format or 'inconnu'} refusé : PNG, JPEG ou WebP attendu")
            if im.width * im.height > PIXELS_MAX:
                raise ErreurImage("image démesurée (plus de 40 millions de pixels)")
            im.verify()  # structure du fichier
        with Image.open(io.BytesIO(brut)) as im:  # verify() rend l'objet inutilisable : on rouvre
            im.seek(0)  # image animée : la première vue seulement
            im = ImageOps.exif_transpose(im)  # photo prise de travers
            transparente = im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)
            im = im.convert("RGBA" if transparente or sorte in ("embleme", "logo") else "RGB")
            im.thumbnail(DIMENSIONS_MAX[sorte], Image.Resampling.LANCZOS)
            sortie = io.BytesIO()
            if im.mode == "RGBA":
                im.save(sortie, format="PNG")
                extension = ".png"
            else:
                im.save(sortie, format="JPEG", quality=88)
                extension = ".jpg"
            return sortie.getvalue(), extension, im.size
    except ErreurImage:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError) as e:
        raise ErreurImage("ce fichier n'est pas une image lisible (ou elle est démesurée)") from e
    except (OSError, ValueError, SyntaxError, EOFError) as e:
        raise ErreurImage("image abîmée ou illisible") from e


def nom_image(code: str, sorte: str, donnees: bytes, extension: str) -> str:
    """concert_a_dakar_arena_20270220_banniere_1a2b3c4d5e.png : le nom change avec le contenu, si bien qu'une
    image remplacée n'efface jamais l'ancienne et qu'aucun cache ne montre l'ancienne à sa place."""
    nom = f"{code.lower()}_{sorte}_{hashlib.sha256(donnees).hexdigest()[:10]}{extension}"
    if not _NOM_FICHIER.fullmatch(nom):
        raise ErreurImage(f"nom de fichier impossible : {nom}")
    return nom


def enregistrer_image(dossier: Path, nom: str, donnees: bytes) -> Path:
    """Écrit l'image dans le dossier des images, d'un seul coup (fichier temporaire puis renommage) :
    le tableau de bord ne lit jamais une image à moitié écrite. Lisible par tous (le tableau de bord tourne
    sous un autre compte), modifiable par le seul service d'admin."""
    if not dossier.is_dir():
        raise ErreurImage(f"dossier des images introuvable : {dossier}")
    final = dossier / nom
    if final.is_file():
        return final  # même contenu, déjà là
    fd, temporaire = tempfile.mkstemp(prefix=".envoi_", suffix=".tmp", dir=dossier)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(donnees)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temporaire, 0o644)
        os.replace(temporaire, final)
    except BaseException:
        try:
            os.unlink(temporaire)
        except OSError:
            pass
        raise
    return final


def a_de_la_transparence(donnees: bytes) -> bool:
    """Image dont une partie au moins est transparente (fond détouré)."""
    from PIL import Image
    with Image.open(io.BytesIO(donnees)) as im:
        return im.mode == "RGBA" and im.getchannel("A").getextrema()[0] < 250


def silhouette_blanche(donnees: bytes) -> bytes:
    """Version blanche d'un logo à fond transparent : même forme, tout en blanc (pour le bordeaux)."""
    from PIL import Image
    with Image.open(io.BytesIO(donnees)) as im:
        im = im.convert("RGBA")
        blanc = Image.new("RGBA", im.size, (255, 255, 255, 0))
        blanc.putalpha(im.getchannel("A"))
        sortie = io.BytesIO()
        blanc.save(sortie, format="PNG")
        return sortie.getvalue()


# ═══════════════════════════════ Réglages du tableau de bord ═══════════════════════════════
# Rangés dans le dossier des images (reglages_tableau_de_bord.json), lus et contrôlés par le tableau de bord à chaque
# affichage complet (parametres.lire_reglages_tdb). Le fichier ne garde que les écarts avec parametres.toml.
class ConflitReglages(Exception):
    """Des réglages ont été enregistrés ailleurs (autre onglet, autre personne) depuis l'ouverture de la page."""


_VERROU_LOCAL = threading.Lock()


def _verrou_reglages() -> threading.Lock:
    """Un seul enregistrement de réglages à la fois dans tout le service."""
    if st is not None and _sous_streamlit():
        @st.cache_resource(show_spinner=False)
        def creer_verrou_reglages() -> threading.Lock:
            return threading.Lock()
        return creer_verrou_reglages()
    return _VERROU_LOCAL


def ecrire_atomique(chemin: Path, texte: str) -> None:
    """Écrit un fichier d'un seul coup (fichier temporaire puis renommage) : le tableau de bord ne lit jamais un
    fichier à moitié écrit. Lisible par tous (le tableau de bord tourne sous un autre compte)."""
    fd, temporaire = tempfile.mkstemp(prefix=".reglages_", suffix=".tmp", dir=chemin.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(texte)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temporaire, 0o644)
        os.replace(temporaire, chemin)
    except BaseException:
        try:
            os.unlink(temporaire)
        except OSError:
            pass
        raise


def contenu_reglages(chemin: Path) -> dict:
    """Contenu du fichier des réglages, pour le réécrire. Un fichier abîmé est mis de côté (« .abime ») au lieu de
    bloquer la page : on repart alors des valeurs de parametres.toml."""
    vide = {"format": 1, "version": 0, "valeurs": {}, "historique": []}
    if not chemin.is_file():
        return vide
    try:
        d = json.loads(chemin.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or not isinstance(d.get("valeurs"), dict):
            raise ValueError("contenu inattendu")
    except (OSError, ValueError) as e:
        JOURNAL.warning("%s abîmé (%s) : mis de côté sous %s.abime", chemin.name, e, chemin.name)
        try:
            os.replace(chemin, chemin.with_name(chemin.name + ".abime"))
        except OSError:
            pass
        return vide
    historique = [h for h in d.get("historique", []) if isinstance(h, dict)] if isinstance(d.get("historique"), list) else []
    return {"format": 1, "version": d["version"] if type(d.get("version")) is int else 0,
            "valeurs": d["valeurs"], "historique": historique[:HISTORIQUE_MAX]}


def historique_reglages(p: Parametres) -> list[dict]:
    """Derniers changements de réglages, les plus récents d'abord (lecture seule)."""
    dossier = p.dossier_images_serveur
    try:
        d = json.loads((dossier / FICHIER_REGLAGES_TDB).read_text(encoding="utf-8")) if dossier else {}
    except (OSError, ValueError):
        return []
    h = d.get("historique") if isinstance(d, dict) else None
    return [x for x in h if isinstance(x, dict)] if isinstance(h, list) else []


def valeur_toml(p_toml: Parametres, cle: str):
    return getattr(p_toml, REGLAGES_TDB[cle].attribut)


def _comparable(v):
    if isinstance(v, (list, tuple)):  # horaires (paires) ou codes d'événements
        return tuple(tuple(x) if isinstance(x, (list, tuple)) else x for x in v)
    return v


def lignes_historique(cle: str, avant, apres) -> list[tuple[str, str, str]]:
    """(réglage, avant, après) en clair ; les horaires, jour par jour."""
    r = REGLAGES_TDB[cle]
    if r.sorte == "horaires":
        return [(f"Horaires du {j}", f"{heure_affichee(a[0])}–{heure_affichee(a[1])}",
                 f"{heure_affichee(b[0])}–{heure_affichee(b[1])}")
                for j, a, b in zip(JOURS_SEMAINE, avant, apres) if tuple(a) != tuple(b)]
    return [(r.libelle, texte_reglage(cle, avant), texte_reglage(cle, apres))]


def maintenant_local(p: Parametres) -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=p.decalage_utc_heures)


def enregistrer_reglages(p_toml: Parametres, modifs: dict, auteur: str, version_lue: int) -> tuple[int, int]:
    """Enregistre des réglages du tableau de bord. modifs : clé → nouvelle valeur, ou None pour revenir à
    parametres.toml (une valeur égale à celle de parametres.toml n'est pas gardée : le fichier ne garde que les écarts).
    Refuse (ConflitReglages) si des réglages ont été enregistrés depuis l'ouverture de la page.
    Renvoie (nouvelle version, nombre de changements visibles)."""
    dossier = p_toml.dossier_images_serveur
    if dossier is None or not dossier.is_dir():
        raise ErreurParametres("le dossier des images est introuvable ([evenements] dossier_images de parametres.toml) : "
                               "les réglages y sont rangés")
    chemin = dossier / FICHIER_REGLAGES_TDB
    with _verrou_reglages():
        contenu = contenu_reglages(chemin)
        if contenu["version"] != version_lue:
            raise ConflitReglages("Des réglages ont été enregistrés ailleurs depuis l'ouverture de cette page (autre onglet "
                                  "ou autre personne). La page affiche maintenant les valeurs à jour : refaites votre changement.")
        avant = {}
        for cle, v in contenu["valeurs"].items():
            try:
                avant[cle] = controler_reglage(cle, v)
            except ErreurParametres:
                pass  # valeur abîmée ou réglage disparu : retiré au passage
        apres = dict(avant)
        for cle, v in modifs.items():
            if v is not None:
                v = controler_reglage(cle, v)
            if v is None or _comparable(v) == _comparable(valeur_toml(p_toml, cle)):
                apres.pop(cle, None)
            else:
                apres[cle] = v
        if {k: _comparable(v) for k, v in apres.items()} == {k: _comparable(v) for k, v in avant.items()}:
            return contenu["version"], 0
        quand = maintenant_local(p_toml).strftime("%d/%m/%Y %H:%M")
        lignes = []
        for cle in modifs:
            a, b = avant.get(cle, valeur_toml(p_toml, cle)), apres.get(cle, valeur_toml(p_toml, cle))
            if _comparable(a) != _comparable(b):
                lignes += [{"quand": quand, "qui": auteur, "reglage": r, "avant": x, "apres": y}
                           for r, x, y in lignes_historique(cle, a, b)]
        contenu["valeurs"] = {k: [list(x) for x in v] if REGLAGES_TDB[k].sorte == "horaires" else v
                              for k, v in apres.items()}
        contenu["version"] += 1
        contenu["maj"] = quand
        contenu["historique"] = (lignes + contenu["historique"])[:HISTORIQUE_MAX]
        ecrire_atomique(chemin, json.dumps(contenu, ensure_ascii=False, indent=1))
    JOURNAL.info("réglages du tableau de bord (compte %s) : %s", auteur,
                 "; ".join(f"{l['reglage']} : {l['avant']} → {l['apres']}" for l in lignes))
    return contenu["version"], len(lignes)


# ═══════════════════════════════ Base de données ═══════════════════════════════
COLONNES = ("code_evenement", "libelle", "libelle_court", "categorie", "date_debut", "date_fin", "gares_concernees",
            "heure_ouverture", "heure_fermeture", "objectif_voyageurs", "fichier_banniere", "fichier_embleme",
            "prevision", "type_prevision", "analogue", "coefficient_validations", "coefficient_ventes", "actif", "date_maj")
COLONNES_SAISIE = ("libelle", "libelle_court", "categorie", "date_debut", "date_fin", "gares_concernees",
                   "heure_ouverture", "heure_fermeture", "objectif_voyageurs", "fichier_banniere", "fichier_embleme",
                   "prevision", "type_prevision", "coefficient_validations", "coefficient_ventes")
CONSEIL_TABLE = ("Mettre la table à jour avec outils/table_ref_evenements.sql (sans danger, à relancer autant que "
                 "besoin) : il ajoute les colonnes, le journal et les droits du compte tdb_evenements.")


def valeurs_saisie(s: Saisie, fichiers: dict) -> list:
    """Valeurs des colonnes de COLONNES_SAISIE, dans l'ordre."""
    return [s.libelle.strip()[:LONGUEUR["libelle"]], s.libelle_court.strip()[:LONGUEUR["court"]] or None, s.categorie,
            s.debut, s.fin, "; ".join(s.gares) or None,
            s.ouverture if s.horaires_speciaux else None, s.fermeture if s.horaires_speciaux else None,
            s.objectif, fichiers.get("banniere"), fichiers.get("embleme"), s.prevision,
            normaliser_famille(s.famille) or None, coefficient(s.effet_validations), coefficient(s.effet_ventes)]


def _explication_sql(e: Exception) -> tuple[str, str]:
    """Erreur SQL Server → (message lisible, quoi faire)."""
    texte = _message(e)
    bas = texte.lower()
    if "pk_ref_evenements" in bas:
        return "Cet identifiant existe déjà.", "Un événement porte déjà ce nom à cette date : modifiez-le depuis la liste."
    if "ck_ref_evenements_heures" in bas:
        return (f"SQL Server a refusé les horaires : {texte}",
                "Si la fin de service passe 04h le lendemain, la base n'accepte pas encore jusqu'à 06h : un administrateur "
                "relance outils/table_ref_evenements.sql (sans danger, il ne change que ce qui manque).")
    if "ck_ref_evenements" in bas:
        return f"SQL Server a refusé une valeur : {texte}", "Vérifier les dates, les horaires et les effets saisis."
    if "permission" in bas or "autorisation" in bas or "denied" in bas or "refus" in bas:
        return (f"Droit manquant au compte de la page d'admin : {texte}",
                "Un administrateur exécute outils/table_ref_evenements.sql dans la base citée par le message : il "
                "donne ses droits au compte tdb_evenements (s'il a été lancé avant la création du compte, le "
                "relancer). Vérification : python verifier_installation.py --admin.")
    if "invalid column" in bas or "nom de colonne non valide" in bas or "invalid object" in bas or "nom d'objet" in bas:
        return f"Table incomplète : {texte}", CONSEIL_TABLE
    return texte, ""


class BaseAdmin:
    """Lectures et écritures de la page d'admin, avec son compte (jamais celui du tableau de bord)."""

    def __init__(self, connexion: dict, ou: str = "[sqlserver_admin]"):
        self.chaine = chaine_connexion_sql(connexion, ou, APPLICATION, lecture_seule=False)
        self.utilisateur = str(connexion.get("utilisateur", "")).strip()
        self.delai_connexion = int(connexion.get("delai_connexion_secondes", 10))
        self.delai_requete = int(connexion.get("delai_requete_secondes", 30))

    def _connexion(self):
        try:
            import pyodbc
        except ImportError as e:
            raise ErreurDonnees("Le module pyodbc n'est pas installé", str(e)) from e
        try:
            cn = pyodbc.connect(self.chaine, timeout=self.delai_connexion, autocommit=False)
        except pyodbc.Error as e:
            raise ErreurDonnees("Connexion à SQL Server impossible", _message(e),
                                "Vérifier la section [sqlserver_admin] des identifiants de la page d'admin "
                                "(serveur, base, compte tdb_evenements, mot de passe, pilote).") from e
        cn.timeout = self.delai_requete
        return cn

    def lire(self, sql: str, params: list | tuple = ()) -> pd.DataFrame:
        import pyodbc
        with closing(self._connexion()) as cn:
            try:
                cur = cn.cursor()
                cur.execute(sql, list(params))
                colonnes = [c[0] for c in cur.description]
                lignes = [tuple(r) for r in cur.fetchall()]
                cn.rollback()  # lecture : rien à valider
            except pyodbc.Error as e:
                msg, conseil = _explication_sql(e)
                raise ErreurDonnees("Lecture impossible", msg, conseil) from e
        return pd.DataFrame.from_records(lignes, columns=colonnes)

    def ecrire(self, sql: str, params: list, auteur: str) -> int:
        """Une écriture, dans une transaction. Le nom du compte connecté est transmis à SQL Server pour le journal
        des modifications (déclencheur trg_ref_evenements_journal)."""
        import pyodbc
        with closing(self._connexion()) as cn:
            cur = cn.cursor()
            try:
                cur.execute("EXEC sp_set_session_context @key = N'auteur', @value = ?", [auteur])
                cur.execute(sql, list(params))
                n = cur.rowcount
                cn.commit()
            except pyodbc.Error as e:
                try:
                    cn.rollback()
                except pyodbc.Error:
                    pass
                msg, conseil = _explication_sql(e)
                if msg.startswith("Droit manquant") and self.utilisateur.lower() == COMPTE_LECTURE:
                    conseil = (f"[sqlserver_admin] utilise {self.utilisateur}, le compte en lecture seule du tableau de "
                               "bord : il lui est interdit d'écrire, exprès. Y mettre le compte tdb_evenements.")
                raise ErreurDonnees("Enregistrement refusé par SQL Server", msg, conseil) from e
        return n

    # ── Lectures ──
    def evenements(self) -> list[dict]:
        df = self.lire(f"SELECT {', '.join(COLONNES)} FROM {TABLE}")
        lignes = []
        for r in df.to_dict("records"):
            for c in ("date_debut", "date_fin"):
                r[c] = pd.Timestamp(r[c]).date() if not _vide(r[c]) else None
            r["date_maj"] = None if _vide(r["date_maj"]) else pd.Timestamp(r["date_maj"]).to_pydatetime()
            r["actif"] = bool(r["actif"]) if not _vide(r["actif"]) else True
            r["categorie"] = str(r["categorie"] or "autre").strip().lower()
            if r["date_debut"] is not None and r["date_fin"] is not None:
                lignes.append(r)
        return lignes

    def gares(self, p: Parametres) -> list[str]:
        """Gares de sql/3_gares.sql, dans leur ordre, lues avec le compte de la page d'admin."""
        fichier = FICHIERS_SQL["gares"]
        try:
            sql = nettoyer_requete(p.lire_sql("gares"), fichier)
        except ErreurParametres as e:
            raise ErreurDonnees(f"Requête {fichier} à corriger", str(e)) from e
        df = self.lire(sql)
        df = df.rename(columns={c: str(c).strip().lower() for c in df.columns})
        if "gare" not in df:
            raise ErreurDonnees(f"{fichier} ne renvoie pas de colonne « gare »")
        vues, out = set(), []
        for g in df["gare"]:
            g = "" if _vide(g) else str(g).strip()
            if g and g not in vues:
                vues.add(g)
                out.append(g)
        return out

    def journal(self, limite: int = 300) -> pd.DataFrame:
        return self.lire(f"SELECT TOP ({int(limite)}) date_action, action, code_evenement, libelle, changements, auteur, outil "
                         f"FROM {TABLE_JOURNAL} ORDER BY date_action DESC, id DESC")

    # ── Écritures ──
    def ajouter(self, code: str, s: Saisie, fichiers: dict, auteur: str) -> None:
        colonnes = ("code_evenement",) + COLONNES_SAISIE + ("actif",)
        sql = (f"INSERT INTO {TABLE} ({', '.join(colonnes)})\n"
               f"VALUES ({', '.join('?' * (len(colonnes) - 1))}, 1)")
        self.ecrire(sql, [code] + valeurs_saisie(s, fichiers), auteur)

    def modifier(self, code: str, s: Saisie, fichiers: dict, date_maj: datetime, auteur: str) -> None:
        """Seulement si personne n'a modifié l'événement depuis son ouverture (date_maj inchangée)."""
        sql = (f"UPDATE {TABLE} SET {', '.join(c + ' = ?' for c in COLONNES_SAISIE)}\n"
               "WHERE code_evenement = ? AND date_maj = ?")
        if self.ecrire(sql, valeurs_saisie(s, fichiers) + [code, date_maj], auteur) != 1:
            raise ErreurDonnees("Modifié entre-temps", "Quelqu'un a modifié ou masqué cet événement pendant votre saisie.",
                                "Revenez à la liste pour voir sa version actuelle, puis refaites votre modification.")

    def changer_actif(self, code: str, actif: bool, date_maj: datetime, auteur: str) -> None:
        sql = f"UPDATE {TABLE} SET actif = ? WHERE code_evenement = ? AND date_maj = ?"
        if self.ecrire(sql, [actif, code, date_maj], auteur) != 1:
            raise ErreurDonnees("Modifié entre-temps", "Quelqu'un a modifié cet événement entre-temps.",
                                "La liste vient d'être relue : refaites l'opération si besoin.")


# ═══════════════════════════════ Commande --empreinte ═══════════════════════════════
def probleme_mot_de_passe(mdp: str) -> str:
    """Pourquoi un mot de passe tapé est refusé ("" : accepté). La saisie cachée n'affiche rien : le message dit
    donc ce que la console a vraiment transmis."""
    if not mdp:
        return ("aucun caractère reçu. Cette fenêtre ne transmet pas la saisie cachée (fenêtre d'exécution d'un "
                "éditeur, PowerShell ISE, Git Bash…) : relancez la commande dans l'invite Anaconda (Anaconda Prompt).")
    if any(unicodedata.category(c) == "Cc" for c in mdp):
        return ("la console a reçu une touche de contrôle au lieu du texte, le plus souvent Ctrl+V qui ne colle pas "
                "dans cette fenêtre : tapez le mot de passe, ou collez-le avec un clic droit.")
    if len(mdp) < 12:
        return f"{len(mdp)} caractère(s) reçu(s), il en faut 12 au moins."
    if mdp != mdp.strip():
        return ("espace au début ou à la fin (copier-coller ?) : retirez-le, sinon il faudrait le retaper à chaque "
                "connexion.")
    return ""


def commande_empreinte() -> int:
    import getpass
    print("Empreinte d'un mot de passe pour la page d'admin des événements.")
    print("12 caractères au moins. Rien ne s'affiche pendant la frappe, c'est normal ; pour coller, clic droit.")
    print("Le mot de passe lui-même n'est écrit nulle part.\n")
    mdp = getpass.getpass("Mot de passe : ")
    probleme = probleme_mot_de_passe(mdp)
    if probleme:
        print(f"Refusé : {probleme}")
        return 1
    if getpass.getpass("Le même, une deuxième fois : ") != mdp:
        print("Refusé : les deux saisies diffèrent.")
        return 1
    print("\nLigne à coller dans la section [admin.comptes] des identifiants de la page d'admin")
    print("(« admin » est le nom du compte, à changer si besoin) :\n")
    print(f"admin = '{empreinte_mot_de_passe(mdp)}'")
    return 0


# ═══════════════════════════════ Interface ═══════════════════════════════
STYLE = f"""<style>
/* ── Barre latérale : même dessin que celle du tableau de bord (logo en haut, menu icône + libellé, compte en bas) ── */
[data-testid="stSidebar"] {{ background: {BORDEAUX}; }}
[data-testid="stSidebarHeader"] {{ display: none; }}
[data-testid="stSidebarUserContent"] {{ padding: 18px 0 20px 0 !important; }}
/* Streamlit remonte chaque texte de 1 rem (marge négative) : sans correction, les entrées du menu se chevauchent */
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] {{ margin-bottom: 0 !important; }}
/* Colonne de la barre sur toute la hauteur de la fenêtre ; le bloc du compte est poussé tout en bas.
   Streamlit enveloppe parfois un conteneur dans une autre <div> : la règle vise l'enfant direct qui le contient. */
.st-key-admin_barre {{ min-height: calc(100vh - 40px); gap: 6px !important; flex-wrap: nowrap !important; }}
.st-key-admin_barre > .st-key-admin_bas, .st-key-admin_barre > :has(.st-key-admin_bas) {{ margin-top: auto !important; }}
.st-key-admin_bas {{ gap: 4px !important; flex-wrap: nowrap !important; }}
.st-key-admin_cookie {{ position: absolute !important; width: 0 !important; height: 0 !important; overflow: hidden; }}
.evt-logo {{ margin: 2px 0 14px 0; }}
.evt-logo-carte {{ background: #FFFFFF; border-radius: 12px; padding: 10px 12px; }}
.evt-logo img {{ width: 100%; height: auto; display: block; }}
[data-testid="stSidebar"] .evt-logo {{ box-sizing: border-box; width: 172px; max-width: 172px !important; margin: 6px auto 18px auto; }}
[data-testid="stSidebar"] .evt-logo-carte {{ padding: 9px 11px; box-shadow: 0 2px 10px rgba(40, 4, 14, .28); }}
[class*="st-key-menu_"] {{ position: relative; width: auto !important; margin-left: 10px; gap: 0 !important; }}
[class*="st-key-nav_"] {{ position: absolute !important; inset: 0; z-index: 5; width: auto !important; margin: 0 !important; }}
[class*="st-key-nav_"] div, [class*="st-key-nav_"] button {{ width: 100% !important; height: 100% !important; }}
[class*="st-key-nav_"] button {{ min-height: 0 !important; opacity: 0; cursor: pointer; }}
.evt-navi {{ display: flex; align-items: center; gap: 12px; min-height: 44px; padding: 4px 8px 4px 14px; border-radius: 10px 0 0 10px;
  color: #FBEEF1; font-size: 13px; font-weight: 600; line-height: 1.3; transition: background .15s; }}
.evt-navi, .evt-navi span {{ color: #FBEEF1 !important; }}
[class*="st-key-menu_"]:hover .evt-navi {{ background: rgba(255, 255, 255, .08); }}
.evt-navi.actif, [class*="st-key-menu_"]:hover .evt-navi.actif {{ background: #A3264A; }}
.evt-navi.actif, .evt-navi.actif span {{ color: #FFFFFF !important; }}
.evt-navi svg {{ flex: none; width: 20px; height: 20px; color: #F5DCE3; }}
.evt-navi.actif svg {{ color: #FFFFFF; }}
.evt-compte {{ display: flex; align-items: flex-start; gap: 9px; padding: 0 12px 2px 24px; font-size: 11.5px; line-height: 1.45; }}
.evt-compte, .evt-compte span {{ color: #FBEEF1 !important; }}
.evt-compte i {{ flex: none; width: 8px; height: 8px; margin-top: 4px; border-radius: 50%; background: #12D483;
  box-shadow: 0 0 0 3px rgba(18, 212, 131, .2); }}
.evt-version {{ padding: 4px 12px 0 24px; font-size: 11px; color: #E9C4CE !important; }}
.evt-ap .carte {{ background: #FFFFFF; border-radius: 10px; padding: 8px 10px; }}
.block-container, [data-testid="stMainBlockContainer"] {{ padding: 2rem 1.2rem 3rem 1.2rem; max-width: 100%; }}
.evt-logo-absent {{ display: block; padding: 10px 12px; border-radius: 12px; background: #FFFFFF; color: #4A5878;
  font-size: 12px; line-height: 1.35; }}
.evt-ap {{ display: flex; gap: 12px; margin: 6px 0 4px 0; }}
.evt-ap > div {{ display: flex; align-items: center; justify-content: center; border-radius: 10px; min-height: 104px; padding: 14px; }}
.evt-ap img {{ display: block; max-width: 100%; max-height: 76px; }}
.evt-ap .rouge {{ flex: 0 0 210px; background: {BORDEAUX}; }}
.evt-ap .clair {{ flex: 1; background: linear-gradient(90deg, #F8FBFF, #EBF4FE); border: 1px solid #E3EBF5; }}
.evt-ap .ban {{ flex: 1; background: linear-gradient(90deg, #F8FBFF, #EBF4FE); border: 1px solid #E3EBF5; padding: 6px; }}
.evt-ap .ban img {{ max-height: 110px; }}
.evt-ap-titre {{ color: #4A5878; font-size: 13px; margin: 8px 0 0 0; }}
.evt-badge {{ display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 13px; font-weight: 700; }}
.evt-avenir {{ background: #E3EEFF; color: #1B4FB8; }} .evt-encours {{ background: #E3F5EA; color: #1E7B4F; }}
.evt-termine {{ background: #EEF0F4; color: #4A5878; }} .evt-masque {{ background: #FFF1E0; color: #9A5B00; }}
.evt-prev {{ display: inline-block; padding: 2px 9px; border-radius: 999px; background: #FBE9EE; color: {BORDEAUX};
  font-size: 13px; font-weight: 700; }}
.evt-petit {{ color: #4A5878; font-size: 13px; line-height: 1.4; }}
.evt-onglet {{ display: inline-block; padding: 6px 14px; border-radius: 10px; background: {BORDEAUX}; color: #FFFFFF;
  font-weight: 700; font-size: 14px; }}
.evt-ctl {{ display: flex; gap: 10px; align-items: flex-start; margin: 0 0 10px 0; font-size: 14px; line-height: 1.4; }}
.evt-ctl .s {{ flex: none; width: 18px; font-weight: 800; }} .evt-ctl .d {{ color: #4A5878; font-size: 13px; }}
.evt-connexion {{ background: {BORDEAUX}; color: #FFFFFF; border-radius: 20px; padding: 48px 44px; }}
.evt-connexion h1 {{ color: #FFFFFF; font-size: 32px; line-height: 1.15; margin: 22px 0 12px 0; }}
.evt-connexion p {{ color: #F3D9E0; font-size: 16px; line-height: 1.6; margin: 0; }}
</style>"""

ETATS_CSS = {"À venir": "evt-avenir", "En cours": "evt-encours", "Terminé": "evt-termine", "Masqué": "evt-masque"}
FILTRES = ("Tous", "À venir", "En cours", "Terminés", "Masqués")
ICONES = {"ok": ("✓", "#1E7B4F"), "info": ("ℹ", "#1B4FB8"), "attention": ("⚠", "#B26A00"), "erreur": ("✗", "#B42318")}
CLES_FORMULAIRE = ("f_libelle", "f_court", "f_categorie", "f_debut", "f_fin", "f_gares", "f_service", "f_ouverture",
                   "f_fermeture", "f_objectif", "f_retirer_banniere", "f_retirer_embleme", "f_prevision", "f_famille",
                   "f_effet_val", "f_effet_ventes")
PREVISIONS = {"auto": None, "oui": True, "non": False}
LIBELLES_PREVISION = {"auto": "Auto", "oui": "Oui", "non": "Non"}
SERVICES = {"habituels": "Horaires habituels", "speciaux": "Horaires spéciaux"}


def _sous_streamlit() -> bool:
    try:
        from streamlit import runtime
        return runtime.exists()
    except Exception:
        return False


def aujourd_hui(p: Parametres) -> date:
    return (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=p.decalage_utc_heures)).date()


def _e(texte) -> str:
    return html.escape(str(texte if texte is not None else ""))


def _data_uri(chemin: Path) -> str:
    return _uri_octets(chemin.read_bytes(), chemin.suffix)


def _data_uri_si(chemin: Path | None) -> str:
    """Comme _data_uri, mais "" si le fichier manque (l'aperçu reste vide au lieu de faire échouer la page)."""
    return _data_uri(chemin) if chemin is not None and chemin.is_file() else ""


def _uri_octets(donnees: bytes, extension: str = ".png") -> str:
    mime = "image/jpeg" if extension.lower() in (".jpg", ".jpeg") else "image/png"
    return f"data:{mime};base64," + base64.b64encode(donnees).decode()


def cle_client() -> str:
    """Adresse du poste, transmise par nginx (X-Real-IP). Le service n'écoute que sur 127.0.0.1 : seul nginx
    peut l'appeler, l'en-tête n'est donc pas falsifiable depuis un poste."""
    try:
        h = st.context.headers
        ip = (h.get("X-Real-Ip") or h.get("X-Real-IP") or "").strip()
        if not ip:
            ip = (h.get("X-Forwarded-For") or "").split(",")[-1].strip()
    except Exception:
        ip = ""
    if not ip:
        ip = str(getattr(st.context, "ip_address", "") or "")
    return ip or "adresse inconnue"


def _verrou(reglages: ReglagesAdmin) -> Verrou:
    @st.cache_resource(show_spinner=False)
    def creer(essais_max: int, blocage_minutes: int) -> Verrou:  # un seul pour tout le service
        return Verrou(essais_max, blocage_minutes)
    return creer(reglages.essais_max, reglages.blocage_minutes)


def _sessions() -> Sessions:
    @st.cache_resource(show_spinner=False)
    def creer_sessions() -> Sessions:  # un seul registre pour tout le service
        return Sessions()
    return creer_sessions()


def lire_cookie() -> str:
    """Jeton de session envoyé par le navigateur à l'ouverture de la page (vide s'il n'y en a pas)."""
    try:
        return str(st.context.cookies.get(COOKIE_SESSION) or "")
    except Exception:
        return ""


def _script_cookie(valeur: str) -> None:
    """Pose (ou efface) le cookie de session depuis la page : Streamlit ne permet pas d'envoyer un en-tête
    Set-Cookie. Le cookie ne contient que le jeton, n'est envoyé qu'à ce site (SameSite=Strict), seulement en HTTPS
    derrière nginx (Secure), et disparaît à la fermeture du navigateur."""
    import streamlit.components.v1 as composants
    texte = json.dumps(f"{COOKIE_SESSION}={valeur}; Path=/; SameSite=Strict")
    composants.html("<script>(function(){var c=" + texte + ";try{var p=window.parent;"
                    "if(p.location.protocol==='https:'){c+='; Secure';}p.document.cookie=c;}"
                    "catch(e){document.cookie=c;}})();</script>", height=0)


def poser_cookie(jeton: str) -> None:
    _script_cookie(jeton)


def effacer_cookie() -> None:
    _script_cookie("; Max-Age=0")


def vider_formulaire() -> None:
    ss = st.session_state
    for k in CLES_FORMULAIRE:
        ss.pop(k, None)
    ss.pop("edition", None)
    ss.pop("_images", None)
    ss["formulaire_n"] = ss.get("formulaire_n", 0) + 1  # nouvelles zones d'envoi d'images, vides


def aller(page: str) -> None:
    if st.session_state.get("page") == "formulaire" and page != "formulaire":
        vider_formulaire()
    if page == "reglages" or st.session_state.get("page") == "reglages":
        vider_reglages()  # la page de réglages repart toujours des valeurs enregistrées
    st.session_state["page"] = page
    st.session_state.pop("confirmer", None)


def ouvrir_formulaire(code: str | None = None) -> None:
    """Ouvre le formulaire, vide (nouvel événement) ou rempli avec la ligne de la table (modification)."""
    ss = st.session_state
    vider_formulaire()
    if code is None:
        s = Saisie()
    else:
        r = next(e for e in ss.get("_evenements", []) if e["code_evenement"] == code)
        s = saisie_depuis_ligne(r)
        ss["edition"] = {"code": code, "date_maj": r["date_maj"], "banniere": r.get("fichier_banniere") or None,
                         "embleme": r.get("fichier_embleme") or None}
    ss.update({"f_libelle": s.libelle, "f_court": s.libelle_court,
               "f_categorie": s.categorie if s.categorie in CATEGORIES else "autre",
               "f_debut": s.debut, "f_fin": s.fin, "f_gares": list(s.gares),
               "f_service": "speciaux" if s.horaires_speciaux else "habituels",
               "f_ouverture": s.ouverture if s.ouverture is not None else 5,
               "f_fermeture": s.fermeture if s.fermeture is not None else 24,
               "f_objectif": s.objectif, "f_retirer_banniere": False, "f_retirer_embleme": False,
               "f_prevision": {None: "auto", True: "oui", False: "non"}[s.prevision], "f_famille": s.famille,
               "f_effet_val": s.effet_validations, "f_effet_ventes": s.effet_ventes})
    ss["page"] = "formulaire"
    ss.pop("confirmer", None)


def _debut_change() -> None:
    ss = st.session_state
    if ss.get("f_debut") and (ss.get("f_fin") is None or ss["f_fin"] < ss["f_debut"]):
        ss["f_fin"] = ss["f_debut"]  # un concert d'un soir : le dernier jour se remplit seul


def _choisir_famille(nom: str) -> None:
    st.session_state["f_famille"] = nom


def _service_change() -> None:
    """Horaires spéciaux choisis : les listes d'heures repartent des horaires de l'événement, ou de 05h-00h."""
    ss = st.session_state
    if ss.get("f_service") == "speciaux":
        ss.setdefault("f_ouverture", 5)
        ss.setdefault("f_fermeture", 24)


def saisie_courante() -> Saisie:
    ss = st.session_state
    return Saisie(libelle=ss.get("f_libelle") or "", libelle_court=ss.get("f_court") or "",
                  categorie=ss.get("f_categorie") or "autre", debut=ss.get("f_debut"), fin=ss.get("f_fin"),
                  gares=list(ss.get("f_gares") or []), horaires_speciaux=ss.get("f_service") == "speciaux",
                  ouverture=ss.get("f_ouverture"), fermeture=ss.get("f_fermeture"), objectif=ss.get("f_objectif"),
                  prevision=PREVISIONS[ss.get("f_prevision") or "auto"], famille=ss.get("f_famille") or "",
                  effet_validations=ss.get("f_effet_val"), effet_ventes=ss.get("f_effet_ventes"))


def image_envoyee(sorte: str) -> tuple[tuple | None, str]:
    """Image choisie dans le formulaire, vérifiée et ré-encodée une seule fois : ((octets, extension, taille) ou
    None, problème)."""
    ss = st.session_state
    fichier = ss.get(f"f_{sorte}_{ss.get('formulaire_n', 0)}")
    if fichier is None:
        return None, ""
    brut = fichier.getvalue()
    cle = (sorte, hashlib.sha256(brut).hexdigest())
    memo = ss.setdefault("_images", {})
    if cle not in memo:
        try:
            memo[cle] = (preparer_image(brut, sorte), "")
        except ErreurImage as e:
            memo[cle] = (None, str(e))
    return memo[cle]


def afficher_controles(controles: list[Controle]) -> None:
    lignes = []
    for c in controles:
        symbole, couleur = ICONES[c.niveau]
        lignes.append(f'<div class="evt-ctl"><span class="s" style="color:{couleur}">{symbole}</span>'
                      f'<div><b>{_e(c.titre)}</b><br><span class="d">{_e(c.detail)}</span></div></div>')
    st.markdown("".join(lignes), unsafe_allow_html=True)


def afficher_erreur(e: ErreurDonnees) -> None:
    st.error(f"**{e.titre}**" + (f"\n\n{e.detail}" if e.detail else "") + (f"\n\n→ {e.conseil}" if e.conseil else ""))


# ── Logo ──
def image_reglee(p: Parametres | None, cle: str) -> Path | None:
    """Image choisie dans les réglages (logo_rouge, logo_clair, banniere), si elle est bien dans le dossier des images."""
    nom = getattr(p, REGLAGES_TDB[cle].attribut, "") if p is not None else ""
    if not nom:
        return None
    chemin, _ = image_evenement(nom, p.dossier_images_serveur)
    return chemin


def chemin_logo(p: Parametres | None, fond: str) -> Path:
    """Logo « rouge » (blanc, pour le bordeaux) ou « clair » (en couleurs) : celui des réglages, sinon celui du projet."""
    return image_reglee(p, f"logo_{fond}") or (LOGO_BLANC if fond == "rouge" else LOGO_COULEURS)


def logo_en_couleurs_sur_rouge(p: Parametres | None) -> bool:
    """Sur le bordeaux : logo intact sur une carte blanche (par défaut), sauf si les réglages demandent le logo blanc."""
    return getattr(p, "logo_fond_rouge", "couleurs") != "blanc"


def html_logo(p: Parametres | None, largeur_max: str = "100%") -> str:
    """Logo à fond transparent posé sur le bordeaux (barre latérale, panneau de connexion) : intact sur une carte
    blanche, ou sa version blanche si les réglages le demandent. Fichier absent : un message le dit, plutôt que de
    disparaître sans explication."""
    carte = logo_en_couleurs_sur_rouge(p)
    chemin = chemin_logo(p, "clair" if carte else "rouge")
    if not chemin.is_file():
        _signaler_logo_absent(chemin)
        try:
            nom = chemin.relative_to(DOSSIER).as_posix()
        except ValueError:
            nom = chemin.name
        return (f'<div class="evt-logo" style="max-width:{largeur_max}"><span class="evt-logo-absent">Logo absent : '
                f'{_e(nom)} (à copier depuis le paquet du projet)</span></div>')
    return (f'<div class="evt-logo{" evt-logo-carte" if carte else ""}" style="max-width:{largeur_max}">'
            f'<img src="{_data_uri(chemin)}" alt="SENTER - Société Nationale de Gestion du Patrimoine du Train Express '
            'Régional"></div>')


def _signaler_logo_absent(chemin: Path) -> None:
    @st.cache_resource(show_spinner=False)
    def une_fois(nom: str) -> bool:  # une ligne au journal par démarrage du service, pas une par affichage
        JOURNAL.warning("logo introuvable : %s (copier assets/%s depuis le paquet du projet)", nom, Path(nom).name)
        return True
    une_fois(str(chemin))


# ── Connexion ──

def page_connexion(reglages: ReglagesAdmin, sessions: Sessions, p: Parametres | None) -> None:
    st.markdown('<style>[data-testid="stSidebar"], [data-testid="collapsedControl"] { display: none; }</style>',
                unsafe_allow_html=True)
    gauche, droite = st.columns([1, 1], gap="large", vertical_alignment="center")
    with gauche:
        st.markdown(
            '<div class="evt-connexion">' + html_logo(p, "300px")
            + "<h1>Administration du tableau de bord</h1><p>Gérez les événements affichés dans le tableau de bord "
              "« Fréquentation des gares » et pris en compte par la prévision, ainsi que ses réglages : logo, pages du "
              "menu, horaires… Tout s'applique sans déploiement.</p></div>",
            unsafe_allow_html=True)
    with droite:
        with st.container(border=True):
            st.subheader("Connexion")
            st.caption("Accès réservé aux personnes chargées des événements.")
            verrou, cle = _verrou(reglages), cle_client()
            plusieurs = len(reglages.comptes) > 1
            with st.form("connexion", clear_on_submit=True, border=False):
                compte = (st.text_input("Identifiant", max_chars=40) if plusieurs else next(iter(reglages.comptes)))
                mot_de_passe = st.text_input("Mot de passe", type="password", max_chars=200)
                envoye = st.form_submit_button("Se connecter", type="primary")
            if envoye:
                attente = verrou.attente(cle)
                if attente:
                    st.error(f"Trop d'essais manqués : réessayez dans {max(1, round(attente / 60))} min.")
                    JOURNAL.warning("connexion refusée pendant le blocage : adresse %s", cle)
                elif verifier_compte(reglages.comptes, str(compte).strip(), mot_de_passe):
                    verrou.reussite(cle)
                    st.session_state.update({"compte": str(compte).strip(), "derniere_activite": time.time(),
                                             "page": "liste",
                                             "jeton": sessions.ouvrir(str(compte).strip(), cle)})
                    JOURNAL.info("connexion : compte %s, adresse %s", compte, cle)
                    st.rerun()
                else:
                    restants = verrou.echec(cle)
                    JOURNAL.warning("échec de connexion : compte %s, adresse %s (%d essai(s) restant(s))",
                                    compte if compte in reglages.comptes else "(inconnu)", cle, restants)
                    st.error(("Identifiant ou mot de passe incorrect." if plusieurs else "Mot de passe incorrect.")
                             + (f" Encore {restants} essai(s) avant le blocage." if restants else
                                f" Accès bloqué {reglages.blocage_minutes} minutes."))
            st.caption(f"Après {reglages.essais_max} essais manqués, l'accès est bloqué {reglages.blocage_minutes} "
                       f"minutes. La session se ferme après {reglages.session_minutes} minutes sans activité.")


# ── Barre latérale ──
_TRAIT = 'viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"'
ICONES_MENU = {
    "liste": f'<svg {_TRAIT}><rect x="3.5" y="5" width="17" height="15.5" rx="2.5"/><path d="M3.5 10h17M8.5 3v4M15.5 3v4"/></svg>',
    "reglages": f'<svg {_TRAIT}><path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2.2"/><circle cx="9" cy="17" r="2.2"/></svg>',
    "journal": f'<svg {_TRAIT}><path d="M3.5 12a8.5 8.5 0 1 0 2.6-6.1"/><path d="M3.5 4.5v4h4"/><path d="M12 8v4.5l3 2"/></svg>',
    "sortie": f'<svg {_TRAIT}><path d="M14 4h4.5A1.5 1.5 0 0 1 20 5.5v13a1.5 1.5 0 0 1-1.5 1.5H14"/><path d="M10 16.5 5.5 12 10 7.5M5.5 12H15"/></svg>',
}
MENU_ADMIN = (("liste", "Événements"), ("reglages", "Réglages"), ("journal", "Journal"))


def _entree_menu(cle: str, libelle: str, actif: bool, cle_bouton: str, **bouton) -> bool:
    """Entrée de menu dessinée comme dans le tableau de bord (icône + libellé), avec un bouton Streamlit invisible
    posé dessus pour le clic."""
    with st.container(key=f"menu_{cle}"):
        st.markdown(f'<div class="evt-navi{" actif" if actif else ""}">{ICONES_MENU[cle]}<span>{_e(libelle)}</span></div>',
                    unsafe_allow_html=True)
        return st.button(libelle, key=cle_bouton, **bouton)


def barre_laterale(compte: str, sessions: Sessions, p: Parametres | None) -> None:
    page = st.session_state.get("page", "liste")
    actif = page if page in ("reglages", "journal") else "liste"
    with st.sidebar:
        with st.container(key="admin_barre"):
            st.markdown(html_logo(p), unsafe_allow_html=True)
            for cle, libelle in MENU_ADMIN:
                _entree_menu(cle, libelle, cle == actif, f"nav_{cle}", on_click=aller, args=(cle,))
            with st.container(key="admin_bas"):
                st.markdown(f'<div class="evt-compte"><i></i><span>Connecté : {_e(compte)}</span></div>',
                            unsafe_allow_html=True)
                if _entree_menu("sortie", "Se déconnecter", False, "nav_sortie"):
                    JOURNAL.info("déconnexion : compte %s", compte)
                    sessions.fermer(st.session_state.get("jeton"))
                    st.session_state.clear()
                    st.rerun()
                st.markdown(f'<div class="evt-version">Version {_e(VERSION_PROJET)}</div>', unsafe_allow_html=True)
                if st.session_state.get("jeton"):  # dans la barre, pour ne rien ajouter sous elle (pas de défilement)
                    with st.container(key="admin_cookie"):
                        poser_cookie(st.session_state["jeton"])  # garde la connexion si la page est rechargée


# ── Liste ──
def page_liste(base: BaseAdmin, p: Parametres, auteur: str) -> None:
    ss = st.session_state
    try:
        evts = base.evenements()
    except ErreurDonnees as e:
        afficher_erreur(e)
        return
    ss["_evenements"] = evts
    jour = aujourd_hui(p)
    for e in evts:
        e["_etat"] = etat(e["actif"], e["date_debut"], e["date_fin"], jour)

    titre, bouton = st.columns([4, 1], vertical_alignment="center")
    with titre:
        st.title("Événements du tableau de bord")
        st.caption("Ce que vous enregistrez ici apparaît dans « Fréquentation des gares » en 10 minutes au plus, "
                   "et dans la prévision dès le lendemain matin.")
    with bouton:
        st.button("＋ Nouvel événement", type="primary", key="nouveau", on_click=ouvrir_formulaire)

    compte = {"Tous": sum(e["actif"] for e in evts), "À venir": 0, "En cours": 0, "Terminés": 0, "Masqués": 0}
    for e in evts:
        compte[{"Terminé": "Terminés", "Masqué": "Masqués"}.get(e["_etat"], e["_etat"])] += 1
    filtre_col, recherche_col = st.columns([3, 1.3], vertical_alignment="center")
    with filtre_col:
        filtre = st.radio("Afficher", FILTRES, key="filtre", horizontal=True, label_visibility="collapsed",
                          format_func=lambda f: f"{f} · {compte[f]}")
    with recherche_col:
        recherche = st.text_input("Rechercher un événement", key="recherche", placeholder="Rechercher un événement",
                                  label_visibility="collapsed")

    voulu = {"Tous": None, "À venir": "À venir", "En cours": "En cours", "Terminés": "Terminé", "Masqués": "Masqué"}[filtre]
    choisis = [e for e in evts if (e["_etat"] == voulu if voulu else e["actif"])]
    if recherche.strip():
        mots = sans_accents(recherche).lower().split()
        choisis = [e for e in choisis
                   if all(m in sans_accents(f"{e['libelle']} {e['code_evenement']} {e.get('gares_concernees') or ''}").lower()
                          for m in mots)]
    choisis.sort(key=lambda e: e["date_debut"], reverse=True)

    if not choisis:
        st.info("Aucun événement à afficher." if evts else
                "Aucun événement pour l'instant : « Nouvel événement » pour ajouter le premier.")
    else:
        largeurs = [3.2, 1.5, 1.3, 1.1, 1.2, 0.9, 1.1]
        entetes = st.columns(largeurs)
        for col, texte in zip(entetes, ("ÉVÉNEMENT", "DATES", "GARES", "SERVICE", "PRÉVISION", "ÉTAT", "ACTIONS")):
            col.caption(texte)
        for e in choisis:
            ligne_evenement(e, largeurs, base, p, auteur, evts)
    st.caption("Masquer retire un événement du tableau de bord et de la prévision sans le supprimer : il reste dans la "
               "liste « Masqués » et se réactive d'un clic. Rien n'est jamais effacé.")


def ligne_evenement(e: dict, largeurs: list, base: BaseAdmin, p: Parametres, auteur: str, evts: list[dict]) -> None:
    ss = st.session_state
    code = e["code_evenement"]
    with st.container(border=True):
        c = st.columns(largeurs, vertical_alignment="center")
        with c[0]:
            vignette, texte = st.columns([1, 2.2], vertical_alignment="center")
            chemin, _ = image_evenement(e.get("fichier_banniere"), p.dossier_images_serveur)
            if chemin is not None:
                vignette.image(chemin.read_bytes(), width=110)
            else:
                vignette.caption("sans bannière")
            modifie = f" · modifié le {e['date_maj']:%d/%m/%Y}" if e.get("date_maj") else ""
            texte.markdown(f"**{_e(e['libelle'])}**<br><span class='evt-petit'>{_e(code)} · "
                           f"{_e(CATEGORIES.get(e['categorie'], e['categorie']))}{modifie}</span>", unsafe_allow_html=True)
        c[1].markdown(f"**{_e(periode_fr(e['date_debut'], e['date_fin']))}**<br>"
                      f"<span class='evt-petit'>{jours(e['date_debut'], e['date_fin'])}</span>", unsafe_allow_html=True)
        c[2].markdown(_e(", ".join(gares_de(e.get("gares_concernees"))) or "Tout le réseau"))
        o, f = e.get("heure_ouverture"), e.get("heure_fermeture")
        c[3].markdown(f"{heure_fr(o)} – {heure_fr(f)}" if not _vide(o) and not _vide(f) else "Habituels")
        s = saisie_depuis_ligne(e)
        if pris_en_compte(s.prevision, s.categorie):
            fam = famille_de(s.famille, s.categorie)
            c[4].markdown(f"<span class='evt-prev'>{'Auto' if s.prevision is None else 'Oui'}</span><br><span class="
                          f"'evt-petit'>{_e('famille ' + fam) if fam else 'sans famille'}</span>", unsafe_allow_html=True)
        else:
            c[4].markdown("<span class='evt-petit'>Non pris en compte</span>", unsafe_allow_html=True)
        c[5].markdown(f"<span class='evt-badge {ETATS_CSS[e['_etat']]}'>{e['_etat']}</span>", unsafe_allow_html=True)
        with c[6]:
            st.button("Modifier", key=f"mod_{code}", on_click=ouvrir_formulaire, args=(code,), width="stretch")
            action = "masquer" if e["actif"] else "reactiver"
            st.button("Masquer" if e["actif"] else "Réactiver", key=f"act_{code}", width="stretch",
                      on_click=lambda: ss.update(confirmer=(code, action)))
        if ss.get("confirmer") == (code, action):
            confirmer_action(e, action, base, auteur, evts)


def confirmer_action(e: dict, action: str, base: BaseAdmin, auteur: str, evts: list[dict]) -> None:
    ss = st.session_state
    code = e["code_evenement"]
    if action == "reactiver":
        autres = [a for a in evts if a["code_evenement"] != code]
        conflits = [c for c in controler(saisie_depuis_ligne(e), code, autres, gares_connues=[], nouveau=False)
                    if c.bloquant]
        if conflits:
            st.error("Réactivation impossible : " + " ".join(f"{c.titre}. {c.detail}" for c in conflits))
            st.button("Fermer", key=f"fermer_{code}", on_click=lambda: ss.pop("confirmer", None))
            return
        st.info(f"Réactiver « {e['libelle']} » ? Il revient dans le tableau de bord et, s'il est pris en compte, "
                "dans la prévision.")
    else:
        st.warning(f"Masquer « {e['libelle']} » ? Il disparaît du tableau de bord et de la prévision ; il reste ici, "
                   "dans « Masqués », et se réactive d'un clic.")
    oui, non, _ = st.columns([1, 1, 4])
    if oui.button("Oui, masquer" if action == "masquer" else "Oui, réactiver", key=f"oui_{code}", type="primary"):
        try:
            base.changer_actif(code, action == "reactiver", e["date_maj"], auteur)
        except ErreurDonnees as err:
            afficher_erreur(err)
            return
        JOURNAL.info("%s : %s (compte %s)", action, code, auteur)
        ss.pop("confirmer", None)
        st.toast(("Masqué : " if action == "masquer" else "Réactivé : ") + e["libelle"])
        st.rerun()
    non.button("Annuler", key=f"non_{code}", on_click=lambda: ss.pop("confirmer", None))


# ── Formulaire ──
def page_formulaire(base: BaseAdmin, p: Parametres, auteur: str) -> None:
    ss = st.session_state
    edition = ss.get("edition")
    nouveau = edition is None
    evts = ss.get("_evenements")
    if evts is None:
        try:
            evts = ss["_evenements"] = base.evenements()
        except ErreurDonnees as e:
            afficher_erreur(e)
            return
    try:
        gares = _gares(base, p)
        erreur_gares = None
    except ErreurDonnees as e:
        gares, erreur_gares = None, e

    s = saisie_courante()
    code = code_evenement(s.libelle, s.debut) if nouveau else edition["code"]
    autres = [e for e in evts if e["code_evenement"] != (None if nouveau else code)]
    controles = controler(s, code, autres, gares, nouveau)
    dossier = p.dossier_images_serveur
    images = {}
    for sorte in ("banniere", "embleme"):
        prete, probleme = image_envoyee(sorte)
        images[sorte] = prete
        nom = NOMS_IMAGES[sorte]
        if probleme:
            controles.append(Controle("erreur", f"{nom} refusée", probleme.capitalize() + ".", True))
        elif prete:
            l, h = prete[2]
            petite = l < LARGEUR_CONSEILLEE[sorte]
            controles.append(Controle("attention" if petite else "ok", f"{nom} prête",
                                      f"{l} × {h} px" + (" : petite, elle sera floue à l'écran." if petite else ".")))
    if dossier is None:
        controles.append(Controle("info", "Images désactivées",
                                  "Le dossier des images n'est pas réglé ([evenements] dossier_images de parametres.toml)."))
    elif not images["banniere"] and (nouveau or not edition.get("banniere") or ss.get("f_retirer_banniere")):
        controles.append(Controle("info", "Sans bannière", "La bannière habituelle s'affichera."))
    peut = not any(c.bloquant for c in controles)

    st.button("← Événements", key="retour", on_click=aller, args=("liste",))
    st.title("Nouvel événement" if nouveau else "Modifier l'événement")
    if erreur_gares:
        afficher_erreur(erreur_gares)
    gauche, droite = st.columns([2, 1], gap="large")

    with droite:
        with st.container(border=True):
            st.markdown("**Aperçu dans le tableau de bord**")
            apercu = None
            if images["banniere"]:
                apercu = images["banniere"][0]
            elif not nouveau and edition.get("banniere") and not ss.get("f_retirer_banniere"):
                chemin, _ = image_evenement(edition["banniere"], dossier)
                apercu = chemin.read_bytes() if chemin else None
            defaut = DOSSIER / "assets" / "banniere_defaut.png"
            if apercu is None and defaut.is_file():
                apercu = defaut.read_bytes()
            if apercu:
                st.image(apercu)
            court = (s.libelle_court or s.libelle or "Événement").strip()
            st.markdown(f"<span class='evt-petit'>Onglet du menu</span> &nbsp;<span class='evt-onglet'>{_e(court)}</span>",
                        unsafe_allow_html=True)
            if not images["banniere"] and apercu is not None and (nouveau or not edition.get("banniere")):
                st.caption("Sans image, la bannière habituelle s'affiche pendant l'événement.")
        with st.container(border=True):
            st.markdown("**Contrôles avant enregistrement**")
            afficher_controles(controles)
        enregistrer, annuler = st.columns(2)
        clic = enregistrer.button("Enregistrer", type="primary", disabled=not peut, key="enregistrer")
        annuler.button("Annuler", key="annuler", on_click=aller, args=("liste",))
        if clic:
            enregistrer_formulaire(base, p, auteur, s, code, nouveau, edition, images)

    with gauche:
        formulaire(s, code, nouveau, gares, evts, p, edition)


def _gares(base: BaseAdmin, p: Parametres) -> list[str]:
    @st.cache_data(ttl=600, show_spinner=False)
    def lire(chaine: str, signature: str) -> list[str]:  # gardée 10 minutes ; les arguments font la clé
        return base.gares(p)
    return lire(hashlib.sha256(base.chaine.encode()).hexdigest(), p.signature())


def formulaire(s: Saisie, code: str, nouveau: bool, gares: list[str] | None, evts: list[dict], p: Parametres,
               edition: dict | None) -> None:
    ss = st.session_state
    n = ss.get("formulaire_n", 0)

    with st.container(border=True):
        st.subheader("L'événement")
        a, b = st.columns([1.4, 1])
        a.text_input("Nom affiché", key="f_libelle", max_chars=LONGUEUR["libelle"], placeholder="Concert à Dakar Arena")
        b.text_input("Nom court (menu, pastilles)", key="f_court", max_chars=LONGUEUR["court"], placeholder="Concert")
        st.radio("Catégorie", list(CATEGORIES), key="f_categorie", horizontal=True, format_func=CATEGORIES.get)
        st.caption("La catégorie choisit le pictogramme de l'onglet. Une fête religieuse n'entre pas dans la prévision "
                   "(le modèle l'apprend déjà comme jour férié).")
        st.markdown(f"Identifiant : `{code}` " + ("<span class='evt-petit'>créé à partir du nom et de la date</span>"
                    if nouveau else "<span class='evt-petit'>ne change plus après le premier enregistrement</span>"),
                    unsafe_allow_html=True)

    with st.container(border=True):
        st.subheader("Dates")
        a, b = st.columns(2)
        bornes = dict(min_value=date(2015, 1, 1), max_value=date(2040, 12, 31), format="DD/MM/YYYY")
        a.date_input("Premier jour", value=None, key="f_debut", on_change=_debut_change, **bornes)
        b.date_input("Dernier jour", value=None, key="f_fin", **bornes)
        st.caption("Bornes comprises. Pour un concert d'un soir, le même jour : le dernier jour se remplit seul.")

    with st.container(border=True):
        st.subheader("Lieu")
        options = list(gares or [])
        options += [g for g in (ss.get("f_gares") or []) if g not in options]  # gare saisie avant, hors de la liste
        st.multiselect("Gares concernées", options, key="f_gares", placeholder="Ajouter une gare…")
        st.caption("La liste vient de Ref_Gares : impossible de mal orthographier une gare. Aucune gare : tout le réseau.")

    with st.container(border=True):
        st.subheader("Service pendant l'événement")
        st.radio("Service", list(SERVICES), key="f_service", horizontal=True, format_func=SERVICES.get,
                 label_visibility="collapsed", on_change=_service_change)
        if ss.get("f_service") == "speciaux":
            a, b = st.columns(2)
            a.selectbox("Premier train", list(range(0, 24)), key="f_ouverture", format_func=heure_fr)
            b.selectbox("Fin de service", list(range(1, FERMETURE_MAX + 1)), key="f_fermeture", format_func=heure_fin_fr)
            st.caption("Pendant l'événement, ces horaires remplacent les horaires habituels dans le tableau de bord : "
                       "cumul depuis l'ouverture, carte de chaleur, « Service fermé ». Après minuit (« 02h (le "
                       "lendemain) ») : le service de la soirée continue la nuit suivante ; les validations d'après "
                       "minuit comptent dans la journée du lendemain.")
        else:
            st.caption("Rien ne change pour le service.")

    with st.container(border=True):
        st.subheader("Objectif de voyageurs (facultatif)")
        st.number_input("Entrées attendues sur toute la durée", min_value=0, max_value=50_000_000, value=None, step=1000,
                        key="f_objectif", placeholder="Vide : aucun objectif")
        st.caption("Affiché comme objectif dans l'onglet de l'événement. C'est une cible : la prévision ne s'en sert pas.")

    with st.container(border=True):
        st.subheader("Images")
        dossier = p.dossier_images_serveur
        if dossier is None:
            st.info("Les images sont désactivées : le dossier des images n'est pas réglé ([evenements] dossier_images de "
                    "parametres.toml). L'événement s'affichera avec la bannière habituelle.")
        else:
            a, b = st.columns(2)
            for col, sorte, types, aide in (
                    (a, "banniere", ["png", "jpg", "jpeg", "webp"], "PNG ou JPEG, environ 820 × 220 px, 5 Mo au plus."),
                    (b, "embleme", ["png"], "PNG blanc sur fond transparent, environ 170 × 240 px (posé sur le bordeaux).")):
                with col:
                    existante = (edition or {}).get(sorte)
                    if existante:
                        chemin, probleme = image_evenement(existante, dossier)
                        if chemin is not None:
                            st.image(chemin.read_bytes(), width=200 if sorte == "banniere" else 80,
                                     caption=f"{NOMS_IMAGES[sorte]} actuelle")
                        else:
                            st.caption(f"{NOMS_IMAGES[sorte]} actuelle introuvable : {probleme}")
                        st.checkbox(f"Retirer l'image actuelle ({NOMS_IMAGES[sorte].lower()})", key=f"f_retirer_{sorte}")
                    st.file_uploader(NOMS_IMAGES[sorte] + (" (facultatif)" if sorte == "embleme" else ""), type=types,
                                     key=f"f_{sorte}_{n}", help=aide)
                    st.caption(aide)
            st.caption("Les images sont redimensionnées et ré-encodées (rien d'autre qu'une image ne passe), puis rangées "
                       "dans le dossier des images du serveur, à part du code. Elles ne vont jamais dans la base.")

    with st.container(border=True):
        st.subheader("Prévision (facultatif)")
        st.caption("Les valeurs par défaut conviennent à la plupart des événements.")
        st.radio("Prise en compte", list(PREVISIONS), key="f_prevision", horizontal=True, format_func=LIBELLES_PREVISION.get)
        st.text_input("Famille d'événements", key="f_famille", max_chars=LONGUEUR["famille"],
                      placeholder="concert, match… (vide : la catégorie)")
        familles = sorted(({famille_de(e.get("type_prevision"), e.get("categorie")) for e in evts}
                           | set(FAMILLES_COURANTES)) - {"", *CATEGORIES_SANS_PREVISION})
        cols = st.columns(min(len(familles), 6) or 1)
        for i, fam in enumerate(familles[:6]):
            cols[i].button(fam, key=f"fam_{fam}", on_click=_choisir_famille, args=(fam,))
        st.caption("Les événements d'une même famille servent d'exemple les uns aux autres : un nouveau concert part de "
                   "l'effet mesuré des concerts précédents.")
        a, b = st.columns(2)
        for col, cle, titre in ((a, "f_effet_val", "Effet attendu sur les validations (%)"),
                                (b, "f_effet_ventes", "Effet attendu sur les ventes (%)")):
            with col:
                st.number_input(titre, min_value=EFFET_MIN, max_value=EFFET_MAX, value=None, step=1, key=cle,
                                placeholder="Vide : mesuré")
                v = ss.get(cle)
                st.caption("Vide : effet moyen de la famille, puis la mesure." if v is None else
                           f"Soit un coefficient ×{str(coefficient(v)).replace('.', ',')} appliqué au réseau.")
        jour = aujourd_hui(p)
        fam = famille_de(s.famille, s.categorie)
        mesures = [e["libelle"] for e in evts if e["actif"] and e["code_evenement"] != code and e["date_debut"] <= jour
                   and pris_en_compte(e.get("prevision"), e.get("categorie"))
                   and famille_de(e.get("type_prevision"), e.get("categorie")) == fam] if fam else []
        st.info(aide_prevision(s, mesures))


def enregistrer_formulaire(base: BaseAdmin, p: Parametres, auteur: str, s: Saisie, code: str, nouveau: bool,
                           edition: dict | None, images: dict) -> None:
    ss = st.session_state
    try:
        # La table a pu changer depuis l'ouverture du formulaire (autre personne) : on recontrôle.
        evts = ss["_evenements"] = base.evenements()
        autres = [e for e in evts if e["code_evenement"] != (None if nouveau else code)]
        bloquants = [c for c in controler(s, code, autres, gares_connues=None, nouveau=nouveau) if c.bloquant]
        if bloquants:
            st.error("Enregistrement impossible : " + " ".join(f"{c.titre}. {c.detail}" for c in bloquants))
            return
        fichiers = {}
        for sorte in ("banniere", "embleme"):
            if images.get(sorte):
                donnees, extension, _ = images[sorte]
                nom = nom_image(code, sorte, donnees, extension)
                enregistrer_image(p.dossier_images_serveur, nom, donnees)
                fichiers[sorte] = nom
            elif not nouveau and not ss.get(f"f_retirer_{sorte}"):
                fichiers[sorte] = edition.get(sorte)
            else:
                fichiers[sorte] = None
        if nouveau:
            base.ajouter(code, s, fichiers, auteur)
        else:
            base.modifier(code, s, fichiers, edition["date_maj"], auteur)
    except ErreurDonnees as e:
        afficher_erreur(e)
        return
    except (ErreurImage, OSError) as e:
        JOURNAL.error("image non enregistrée (%s) : %s", code, e)
        st.error(f"Image non enregistrée : {e}. Rien n'a été modifié dans la table.")
        return
    JOURNAL.info("%s : %s (compte %s)", "ajout" if nouveau else "modification", code, auteur)
    ss["resume"] = {"nouveau": nouveau, "code": code, "libelle": s.libelle.strip(), "debut": s.debut, "fin": s.fin,
                    "gares": ", ".join(s.gares) or "Tout le réseau",
                    "prevision": aide_prevision(s, []) if not pris_en_compte(s.prevision, s.categorie) else
                    ("pris en compte, famille « " + famille_de(s.famille, s.categorie) + " »"
                     if famille_de(s.famille, s.categorie) else "pris en compte")}
    vider_formulaire()
    ss["page"] = "enregistre"
    st.rerun()


# ── Confirmation ──
def page_enregistre() -> None:
    r = st.session_state.get("resume")
    if not r:
        aller("liste")
        st.rerun()
    with st.container(border=True):
        st.success("Événement enregistré" if r["nouveau"] else "Modification enregistrée")
        st.markdown(f"**{_e(r['libelle'])}** — `{r['code']}`")
        st.markdown(f"{_e(periode_fr(r['debut'], r['fin']))} · {_e(r['gares'])} · prévision : {_e(r['prevision'])}",
                    unsafe_allow_html=True)
        st.markdown("**Et maintenant ?**")
        st.markdown("1. **Tableau de bord** : l'événement y apparaît dans 10 minutes au plus (bannière, onglet, horaires).\n"
                    "2. **Prévision** : le job du matin en tient compte dès demain (ajout ou modification de moins de "
                    "2 jours).\n"
                    "3. **Mesure** : le lendemain de chaque journée d'événement, l'effet réel est mesuré et remplace "
                    "le point de départ.")
        a, b, _ = st.columns([1, 1.4, 3])
        a.button("Voir la liste", type="primary", key="vers_liste", on_click=aller, args=("liste",))
        b.button("Ajouter un autre événement", key="autre", on_click=ouvrir_formulaire)


# ── Journal ──
def page_journal(base: BaseAdmin) -> None:
    st.title("Journal des modifications")
    st.caption("Chaque ajout, modification ou masquage, fait ici ou avec SSMS : quand, qui, et ce qui a changé "
               "(300 dernières lignes).")
    try:
        df = base.journal()
    except ErreurDonnees as e:
        if "ref_evenements_journal" in (e.detail or "").lower() or "table incompl" in (e.detail or "").lower():
            st.warning("Le journal n'est pas encore en place : exécuter outils/table_ref_evenements.sql (bloc 4 bis), "
                       "qui crée la table du journal et son déclencheur, et donne au compte tdb_evenements le droit de le lire.")
        else:
            afficher_erreur(e)
        return
    if df.empty:
        st.info("Aucune modification notée pour l'instant.")
        return
    evts = ["Tous"] + sorted(df["code_evenement"].dropna().unique().tolist())
    choix = st.selectbox("Événement", evts, key="journal_evt")
    if choix != "Tous":
        df = df[df["code_evenement"] == choix]
    df = df.assign(action=df["action"].map({"ajout": "Ajout", "modification": "Modification", "masquage": "Masquage",
                                            "reactivation": "Réactivation", "suppression": "Suppression"}).fillna(df["action"]))
    st.dataframe(df[["date_action", "action", "libelle", "code_evenement", "changements", "auteur", "outil"]],
                 hide_index=True, column_config={
                     "date_action": st.column_config.DatetimeColumn("Date", format="DD/MM/YYYY HH:mm"),
                     "action": "Action", "libelle": "Événement", "code_evenement": "Identifiant",
                     "changements": st.column_config.TextColumn("Ce qui a changé", width="large"),
                     "auteur": "Par", "outil": "Outil"})



# ── Réglages du tableau de bord ──
SECTIONS_REGLAGES = {
    "pages": ("page_suivi", "page_charge", "page_tv_menu", "onglet_evenement", "page_comparaison", "evenement_jours_avant",
              "evenement_jours_apres", "evenements_reaffiches"),
    "affichage": ("rafraichissement_secondes", "alerte_retard_minutes", "semaines_reference"),
    "horaires": ("horaires_normaux",),
    "exploitation": ("parc_rames", "capacite_rame"),
}
LIBELLES_PAGES = {"page_suivi": "Suivi des trains", "page_charge": "Serpent de charge", "page_tv_menu": "Écran TV",
                  "onglet_evenement": "Onglet de l'événement en cours",
                  "page_comparaison": "Page « Comparaison des événements »"}
AIDES_PAGES = {"page_tv_menu": "Retire seulement l'entrée du menu : l'adresse des écrans (?page=tv) reste active.",
               "onglet_evenement": "Onglet et résumé de l'événement mis en avant, pendant la période choisie dessous.",
               "page_comparaison": "Les visiteurs y choisissent eux-mêmes les événements à comparer (6 au plus)."}


def vider_reglages() -> None:
    """Oublie les saisies de la page de réglages : elle repartira des valeurs enregistrées."""
    ss = st.session_state
    for k in [k for k in ss if str(k).startswith("r_")]:
        ss.pop(k, None)
    ss.pop("_images_reglages", None)
    ss["reglages_n"] = ss.get("reglages_n", 0) + 1  # zones d'envoi d'images vidées


def _vers_widgets(cle: str, valeur) -> dict:
    """Valeur d'un réglage → valeurs des champs de la page (un nombre est ramené dans les bornes du champ)."""
    r = REGLAGES_TDB[cle]
    if r.sorte == "horaires":
        d = {}
        for i, (o, fin) in enumerate(valeur):
            d[f"r_hor_o_{i}"], d[f"r_hor_f_{i}"] = int(o), int(fin)
        return d
    if r.sorte == "nombre":
        valeur = min(max(int(valeur), r.mini), r.maxi)
    return {f"r_{cle}": valeur}


def _depuis_widgets(cle: str):
    ss = st.session_state
    if REGLAGES_TDB[cle].sorte == "horaires":
        return [[ss.get(f"r_hor_o_{i}"), ss.get(f"r_hor_f_{i}")] for i in range(7)]
    return ss.get(f"r_{cle}")


def _message_section(section: str) -> None:
    m = st.session_state.get("_msg_reglages")
    if m and m[0] == section:
        st.session_state.pop("_msg_reglages", None)
        {"success": st.success, "warning": st.warning, "error": st.error}[m[1]](m[2])


def _ecrire(section: str, p_toml: Parametres, auteur: str, modifs: dict, reussite: str) -> bool:
    """Enregistre et prépare le message de la section ; False si rien n'a pu être écrit."""
    ss = st.session_state
    try:
        _, n = enregistrer_reglages(p_toml, modifs, auteur, ss.get("_reglages_version_lue", 0))
    except ConflitReglages as e:
        vider_reglages()
        ss["_msg_reglages"] = (section, "warning", str(e))
        return False
    except (ErreurParametres, ErreurImage) as e:
        ss["_msg_reglages"] = (section, "error", f"Rien n'a été enregistré : {e}.")
        return False
    except OSError as e:
        JOURNAL.error("réglages : écriture impossible dans %s : %s", p_toml.dossier_images_serveur, e)
        ss["_msg_reglages"] = (section, "error", "Rien n'a été enregistré : le dossier des images refuse l'écriture "
                                                 "(détail dans le journal du service).")
        return False
    ss["_msg_reglages"] = (section, "success", reussite if n else "Aucun changement : rien à enregistrer.")
    return True


def _enregistrer_section(section: str, p_toml: Parametres, auteur: str) -> None:
    ss = st.session_state
    if section == "horaires":
        for i, jour in enumerate(JOURS_SEMAINE):
            if ss.get(f"r_hor_o_{i}") is None or ss.get(f"r_hor_f_{i}") is None or ss[f"r_hor_o_{i}"] >= ss[f"r_hor_f_{i}"]:
                ss["_msg_reglages"] = (section, "error", f"Rien n'a été enregistré : le {jour}, la fermeture doit venir "
                                                         "après l'ouverture.")
                return
    _ecrire(section, p_toml, auteur, {cle: _depuis_widgets(cle) for cle in SECTIONS_REGLAGES[section]},
            "Enregistré : le tableau de bord l'applique en moins d'une minute.")


def _retablir_section(section: str, p_toml: Parametres, auteur: str) -> None:
    ss = st.session_state
    if _ecrire(section, p_toml, auteur, {cle: None for cle in SECTIONS_REGLAGES[section]},
               "Valeurs de parametres.toml rétablies."):
        for cle in SECTIONS_REGLAGES[section]:
            ss.update(_vers_widgets(cle, valeur_toml(p_toml, cle)))


def image_reglage_envoyee(cle: str) -> tuple[tuple | None, str]:
    """Image choisie dans la page de réglages, vérifiée et ré-encodée une seule fois : ((octets, extension, taille) ou
    None, problème)."""
    ss = st.session_state
    fichier = ss.get(f"r_up_{cle}_{ss.get('reglages_n', 0)}")
    if fichier is None:
        return None, ""
    brut = fichier.getvalue()
    sorte = "banniere" if cle == "banniere" else "logo"
    memo = ss.setdefault("_images_reglages", {})
    k = (sorte, hashlib.sha256(brut).hexdigest())
    if k not in memo:
        try:
            memo[k] = (preparer_image(brut, sorte), "")
        except ErreurImage as e:
            memo[k] = (None, str(e))
    return memo[k]


def logos_a_enregistrer() -> dict:
    """Logos prêts à enregistrer : {"logo_rouge": octets PNG, "logo_clair": octets PNG}. La version blanche est créée
    à partir du logo en couleurs quand seul celui-ci est envoyé (s'il a un fond transparent et si la case est cochée)."""
    rouge, _ = image_reglage_envoyee("logo_rouge")
    clair, _ = image_reglage_envoyee("logo_clair")
    logos = {}
    if rouge:
        logos["logo_rouge"] = rouge[0]
    if clair:
        logos["logo_clair"] = clair[0]
        if not rouge and st.session_state.get("r_silhouette", True) and a_de_la_transparence(clair[0]):
            logos["logo_rouge"] = silhouette_blanche(clair[0])
    return logos


def _enregistrer_images(section: str, p_toml: Parametres, auteur: str) -> None:
    ss = st.session_state
    try:
        if section == "logo":
            envois = {cle: (octets, ".png") for cle, octets in logos_a_enregistrer().items()}
        else:
            img, _ = image_reglage_envoyee("banniere")
            envois = {"banniere": (img[0], img[1])} if img else {}
        modifs = {}
        for cle, (octets, extension) in envois.items():
            nom = f"{cle}_{hashlib.sha256(octets).hexdigest()[:16]}{extension}"
            enregistrer_image(p_toml.dossier_images_serveur, nom, octets)
            modifs[cle] = nom
    except (ErreurImage, OSError) as e:
        JOURNAL.error("réglages : image non enregistrée : %s", e)
        ss["_msg_reglages"] = (section, "error", f"Rien n'a été enregistré : {e}.")
        return
    if not modifs:
        ss["_msg_reglages"] = (section, "warning", "Choisissez d'abord une image.")
        return
    if _ecrire(section, p_toml, auteur, modifs, ("Logo enregistré" if section == "logo" else "Bannière enregistrée")
               + " : le tableau de bord l'affiche en moins d'une minute."):
        n = ss.get("reglages_n", 0)
        for cle in ("logo_rouge", "logo_clair", "banniere"):
            ss.pop(f"r_up_{cle}_{n}", None)
        ss["reglages_n"] = n + 1  # zones d'envoi vidées


def _choix_logo_change(p_toml: Parametres, auteur: str) -> None:
    """Bascule du logo sur le bordeaux (en couleurs sur carte blanche / blanc) : enregistrée tout de suite."""
    choix = st.session_state.get("r_logo_fond_rouge")
    _ecrire("logo", p_toml, auteur, {"logo_fond_rouge": choix},
            "Enregistré : sur le bordeaux, logo " + texte_reglage("logo_fond_rouge", choix)
            + ". Le tableau de bord l'affiche en moins d'une minute.")


def _retablir_images(section: str, cles: tuple, p_toml: Parametres, auteur: str) -> None:
    _ecrire(section, p_toml, auteur, {cle: None for cle in cles},
            ("Logos" if section == "logo" else "Bannière") + " du projet rétablis : affichés en moins d'une minute.")


def _boutons_section(section: str, p_toml: Parametres, auteur: str) -> None:
    a, b, _ = st.columns([1.2, 1, 2])
    a.form_submit_button("Enregistrer", type="primary", on_click=_enregistrer_section, args=(section, p_toml, auteur))
    b.form_submit_button("Rétablir", type="tertiary", on_click=_retablir_section, args=(section, p_toml, auteur),
                         help="Revenir aux valeurs de parametres.toml")


def _ecarts(section: str, valeurs: dict) -> None:
    """Rappelle ce qui est réglé ici plutôt que dans parametres.toml."""
    noms = [REGLAGES_TDB[c].libelle for c in SECTIONS_REGLAGES.get(section, (section,)) if c in valeurs]
    st.caption(("Réglé ici : " + ", ".join(noms) + ". « Rétablir » revient à parametres.toml.") if noms
               else "Valeurs de parametres.toml.")


def bloc_logos(p_toml: Parametres, p_eff: Parametres, valeurs: dict, auteur: str) -> None:
    ss = st.session_state
    n = ss.get("reglages_n", 0)
    with st.container(border=True):
        st.subheader("Logo")
        _message_section("logo")
        st.caption("Deux versions à fond transparent : en couleurs (le logo intact) et blanche. Sur les fonds clairs (écran "
                   "TV), toujours en couleurs.")
        ss.setdefault("r_logo_fond_rouge", p_eff.logo_fond_rouge)
        st.radio("Sur le bordeaux (barres latérales, connexion)", [v for v, _ in REGLAGES_TDB["logo_fond_rouge"].choix],
                 key="r_logo_fond_rouge", horizontal=True, on_change=_choix_logo_change, args=(p_toml, auteur),
                 format_func=lambda v: {"couleurs": "Logo en couleurs, sur une carte blanche", "blanc": "Logo blanc"}[v])
        rouge, probleme_rouge = image_reglage_envoyee("logo_rouge")
        clair, probleme_clair = image_reglage_envoyee("logo_clair")
        ss.setdefault("r_silhouette", True)
        nouveaux = logos_a_enregistrer() if (rouge or clair) else {}
        src_rouge = (_uri_octets(nouveaux["logo_rouge"]) if "logo_rouge" in nouveaux
                     else _data_uri_si(chemin_logo(p_eff, "rouge")))
        src_clair = (_uri_octets(nouveaux["logo_clair"]) if "logo_clair" in nouveaux
                     else _data_uri_si(chemin_logo(p_eff, "clair")))
        sur_rouge = (f'<div class="carte"><img src="{src_clair}" alt=""></div>'
                     if ss.get("r_logo_fond_rouge") != "blanc" else f'<img src="{src_rouge}" alt="">')
        st.markdown(f'<div class="evt-ap"><div class="rouge">{sur_rouge}</div>'
                    f'<div class="clair"><img src="{src_clair}" alt=""></div></div>', unsafe_allow_html=True)
        reglees = [c for c in ("logo_rouge", "logo_clair") if c in valeurs]
        st.caption("Aperçu des nouveaux logos : rien n'est encore enregistré." if nouveaux else
                   ("Logos actuels : envoyés dans cette page." if reglees else "Logos actuels : ceux du projet (SENTER)."))
        a, b = st.columns(2)
        a.file_uploader("Nouveau logo en couleurs", type=["png", "webp", "jpg", "jpeg"], key=f"r_up_logo_clair_{n}",
                        help="Le logo intact, PNG à fond transparent, 5 Mo au plus.")
        b.file_uploader("Nouveau logo blanc", type=["png", "webp", "jpg", "jpeg"], key=f"r_up_logo_rouge_{n}",
                        help="PNG blanc à fond transparent, 5 Mo au plus : sert si « Logo blanc » est choisi.")
        for nom, probleme in (("Logo en couleurs", probleme_clair), ("Logo blanc", probleme_rouge)):
            if probleme:
                st.error(f"{nom} refusé : {probleme}.")
        for nom, img in (("Le logo en couleurs", clair), ("Le logo blanc", rouge)):
            if img and not a_de_la_transparence(img[0]):
                st.warning(f"{nom} n'a pas de fond transparent : un rectangle s'affichera autour.")
        if clair and not rouge and a_de_la_transparence(clair[0]):
            st.checkbox("Créer aussi la version blanche (même forme, tout en blanc)", key="r_silhouette")
        c, d, _ = st.columns([1.4, 1.4, 1])
        c.button("Enregistrer", type="primary", key="r_btn_logos", disabled=not nouveaux, on_click=_enregistrer_images,
                 args=("logo", p_toml, auteur))
        if reglees:
            d.button("Revenir aux logos du projet", key="r_btn_logos_projet", on_click=_retablir_images,
                     args=("logo", ("logo_rouge", "logo_clair"), p_toml, auteur),
                     help="Fichiers du projet (SENTER) ; le choix pour le bordeaux ne change pas.")


def bloc_banniere(p_toml: Parametres, p_eff: Parametres, valeurs: dict, auteur: str) -> None:
    n = st.session_state.get("reglages_n", 0)
    with st.container(border=True):
        st.subheader("Bannière de l'en-tête")
        _message_section("banniere")
        st.caption("Affichée dans l'en-tête quand aucun événement n'est mis en avant.")
        nouvelle, probleme = image_reglage_envoyee("banniere")
        if nouvelle:
            src = _uri_octets(nouvelle[0], nouvelle[1])
        else:
            src = _data_uri_si(image_reglee(p_eff, "banniere") or DOSSIER / "assets" / "banniere_defaut.png")
        st.markdown(f'<div class="evt-ap"><div class="ban"><img src="{src}" alt=""></div></div>', unsafe_allow_html=True)
        st.caption("Aperçu de la nouvelle bannière : rien n'est encore enregistré." if nouvelle else
                   ("Bannière actuelle : envoyée dans cette page." if "banniere" in valeurs else
                    "Bannière actuelle : celle du projet."))
        st.file_uploader("Nouvelle bannière", type=["png", "jpg", "jpeg", "webp"], key=f"r_up_banniere_{n}",
                         help="PNG ou JPEG, environ 820 × 220 px, 5 Mo au plus.")
        if probleme:
            st.error(f"Bannière refusée : {probleme}.")
        c, d, _ = st.columns([1.4, 1.4, 1])
        c.button("Enregistrer", type="primary", key="r_btn_banniere", disabled=nouvelle is None,
                 on_click=_enregistrer_images, args=("banniere", p_toml, auteur))
        if "banniere" in valeurs:
            d.button("Revenir à la bannière du projet", key="r_btn_banniere_projet", on_click=_retablir_images,
                     args=("banniere", ("banniere",), p_toml, auteur))


def evenements_termines(base: "BaseAdmin", jour: date) -> list[dict]:
    """Événements affichés et terminés, du plus récent au plus ancien (onglets que l'on peut garder au menu). Un code
    saisi à la main avec d'autres caractères que lettres, chiffres, « _ » et « - » n'est pas proposé."""
    return sorted((e for e in base.evenements() if e["actif"] and e["date_fin"] < jour
                   and CODE_EVENEMENT.fullmatch(str(e["code_evenement"]))),
                  key=lambda e: (e["date_fin"], e["date_debut"]), reverse=True)


def libelle_evenement(e: dict) -> str:
    d0, d1 = e["date_debut"], e["date_fin"]
    return f"{e['libelle']} · " + (f"{d0:%d/%m/%Y}" if d0 == d1 else f"{d0:%d/%m} → {d1:%d/%m/%Y}")


def bloc_pages(p_toml: Parametres, valeurs: dict, auteur: str, base: "BaseAdmin | None" = None) -> None:
    ss = st.session_state
    termines, probleme = [], ""
    if base is not None:
        try:
            termines = evenements_termines(base, aujourd_hui(p_toml))
        except ErreurDonnees as e:
            probleme = e.titre
    actuels = [c for c in ss.get("r_evenements_reaffiches") or [] if isinstance(c, str)]
    if probleme or base is None:  # liste illisible : on garde le choix tel quel (rien n'est retiré sans qu'on le voie)
        actuels = actuels[:REAFFICHES_MAX]
        noms = {c: c for c in actuels}
    else:
        noms = {e["code_evenement"]: libelle_evenement(e) for e in termines}
        actuels = [c for c in actuels if c in noms][:REAFFICHES_MAX]  # masqué, supprimé ou à venir : plus proposé
    ss["r_evenements_reaffiches"] = actuels
    with st.form("form_reglages_pages", border=True):
        st.subheader("Pages du menu")
        _message_section("pages")
        for cle in ("page_suivi", "page_charge", "page_tv_menu", "onglet_evenement", "page_comparaison"):
            st.toggle(LIBELLES_PAGES[cle], key=f"r_{cle}", help=AIDES_PAGES.get(cle))
        a, b = st.columns(2)
        a.number_input("Onglet visible … jours avant le début", min_value=0, max_value=60, step=1,
                       key="r_evenement_jours_avant")
        b.number_input("… et jours après la fin", min_value=0, max_value=60, step=1, key="r_evenement_jours_apres")
        st.multiselect(f"Réafficher les onglets d'événements terminés ({REAFFICHES_MAX} au plus)", list(noms),
                       key="r_evenements_reaffiches", max_selections=REAFFICHES_MAX, format_func=lambda c: noms.get(c, c),
                       placeholder="Aucun : choisir des événements terminés", disabled=bool(probleme),
                       help="Du plus récent au plus ancien. Leur onglet reste dans le menu du tableau de bord.")
        st.caption("Chaque événement choisi garde son onglet dans le menu du tableau de bord : sa page s'affiche en bilan "
                   "(journées complètes). Le retirer d'ici retire seulement l'onglet ; l'événement reste dans la page "
                   "Comparaison." if not probleme else
                   f"Liste des événements indisponible ({probleme}) : les onglets déjà choisis restent affichés.")
        _ecarts("pages", valeurs)
        _boutons_section("pages", p_toml, auteur)


def bloc_affichage(p_toml: Parametres, valeurs: dict, auteur: str) -> None:
    with st.form("form_reglages_affichage", border=True):
        st.subheader("Affichage et alertes")
        _message_section("affichage")
        st.number_input("Rafraîchissement automatique (secondes)", min_value=15, max_value=600, step=5,
                        key="r_rafraichissement_secondes", help="Fréquence de mise à jour de l'écran (15 à 600).")
        st.number_input("Alerte « données en retard » après (minutes)", min_value=5, max_value=240, step=5,
                        key="r_alerte_retard_minutes",
                        help="Pendant les heures de service, sans nouvelle validation depuis ce délai (5 à 240).")
        st.number_input("Semaines de référence (« habituelle »)", min_value=1, max_value=12, step=1,
                        key="r_semaines_reference", help="Base des comparaisons et de la carte de chaleur (1 à 12).")
        _ecarts("affichage", valeurs)
        _boutons_section("affichage", p_toml, auteur)


def bloc_horaires(p_toml: Parametres, valeurs: dict, auteur: str) -> None:
    with st.form("form_reglages_horaires", border=True):
        st.subheader("Horaires de service")
        _message_section("horaires")
        st.caption("Servent au cumul depuis l'ouverture, à l'alerte de retard et à la carte de chaleur (heures fermées "
                   "hachurées). Un événement aux horaires spéciaux les remplace pendant ses dates.")
        for i, jour in enumerate(JOURS_SEMAINE):
            a, b, c = st.columns([1, 1.3, 1.3], vertical_alignment="bottom")
            a.markdown(jour.capitalize())
            vue = "visible" if i == 0 else "collapsed"
            b.selectbox("Ouverture", list(range(0, 24)), key=f"r_hor_o_{i}", format_func=heure_affichee,
                        label_visibility=vue)
            c.selectbox("Fermeture", list(range(1, 25)), key=f"r_hor_f_{i}", format_func=heure_affichee,
                        label_visibility=vue)
        _ecarts("horaires", valeurs)
        _boutons_section("horaires", p_toml, auteur)


def bloc_exploitation(p_toml: Parametres, valeurs: dict, auteur: str) -> None:
    with st.form("form_reglages_exploitation", border=True):
        st.subheader("Exploitation")
        _message_section("exploitation")
        st.caption("Servent au taux de charge (page Serpent de charge).")
        a, b = st.columns(2)
        a.number_input("Rames disponibles", min_value=1, max_value=200, step=1, key="r_parc_rames")
        b.number_input("Places par rame (assises + debout)", min_value=1, max_value=5000, step=10, key="r_capacite_rame")
        _ecarts("exploitation", valeurs)
        _boutons_section("exploitation", p_toml, auteur)


def page_reglages(p_toml: Parametres, p_eff: Parametres, valeurs: dict, version: int, avertissements: list,
                  auteur: str, base: "BaseAdmin | None" = None) -> None:
    ss = st.session_state
    st.title("Réglages du tableau de bord")
    st.caption("Ce qui est enregistré ici remplace la valeur de parametres.toml. « Rétablir » revient à la valeur du fichier.")
    dossier = p_toml.dossier_images_serveur
    if dossier is None or not dossier.is_dir():
        st.warning("Les réglages sont rangés dans le dossier des images, qui est introuvable"
                   + (f" ({dossier})" if dossier else "") + " : régler [evenements] dossier_images dans parametres.toml "
                   "(sous Linux : sudo scripts_linux/4_demarrage_automatique.sh admin le crée).")
        return
    for a in avertissements:
        st.warning(a)
    st.info("Appliqué au tableau de bord en moins d'une minute, écrans TV compris : sans redémarrage ni déploiement.")
    ss["_reglages_version_lue"] = version
    for cles in SECTIONS_REGLAGES.values():
        for cle in cles:
            for k, v in _vers_widgets(cle, getattr(p_eff, REGLAGES_TDB[cle].attribut)).items():
                if k not in ss:
                    ss[k] = v
    for gauche_bloc, droite_bloc in ((lambda: bloc_logos(p_toml, p_eff, valeurs, auteur),
                                      lambda: bloc_banniere(p_toml, p_eff, valeurs, auteur)),
                                     (lambda: bloc_pages(p_toml, valeurs, auteur, base),
                                      lambda: bloc_affichage(p_toml, valeurs, auteur)),
                                     (lambda: bloc_horaires(p_toml, valeurs, auteur),
                                      lambda: bloc_exploitation(p_toml, valeurs, auteur))):
        gauche, droite = st.columns(2, gap="medium")
        with gauche:
            gauche_bloc()
        with droite:
            droite_bloc()
    with st.container(border=True):
        st.subheader("Dernières modifications")
        historique = historique_reglages(p_toml)[:30]
        if not historique:
            st.caption("Aucun changement pour l'instant : le tableau de bord suit parametres.toml.")
        else:
            st.dataframe(pd.DataFrame(historique, columns=["quand", "qui", "reglage", "avant", "apres"]), hide_index=True,
                         column_config={"quand": "Quand", "qui": "Par", "reglage": "Réglage", "avant": "Avant",
                                        "apres": "Après"})


# ── Point d'entrée ──
def interface() -> None:
    trop_ancien = probleme_version_streamlit()  # Streamlit trop ancien : message clair plutôt qu'une erreur Python
    st.set_page_config(page_title="Administration du tableau de bord", page_icon="📅", layout="wide",
                       initial_sidebar_state="expanded" if trop_ancien else LARGEUR_BARRE)
    if trop_ancien:
        st.error(trop_ancien)
        st.stop()
    st.markdown(STYLE, unsafe_allow_html=True)
    ss = st.session_state
    try:
        p = charger_parametres(identifiants=False, reglages_tdb=False)  # valeurs de parametres.toml seules
        reglages = lire_reglages_admin()
    except ErreurParametres as e:
        JOURNAL.error("réglages : %s", e)
        st.error("La page d'administration n'est pas configurée. Le détail est dans le journal du service.")
        return
    valeurs_tdb, version_tdb, avertissements_tdb = lire_reglages_tdb(p)
    p_eff = appliquer_reglages_tdb(replace(p), valeurs_tdb)  # ce que le tableau de bord affiche (logo compris)

    sessions, duree = _sessions(), reglages.session_minutes * 60
    if not ss.get("compte"):
        # Page rechargée (nouvelle session Streamlit) : le jeton du cookie retrouve la session encore active.
        jeton = lire_cookie()
        compte = sessions.retrouver(jeton, cle_client(), duree) if jeton else None
        if compte in reglages.comptes:
            ss.update({"compte": compte, "jeton": jeton, "derniere_activite": time.time(), "page": "liste"})
            JOURNAL.info("session retrouvée après rechargement : compte %s, adresse %s", compte, cle_client())
        else:
            if jeton:
                effacer_cookie()  # jeton expiré, fermé ou d'un autre poste
            page_connexion(reglages, sessions, p_eff)
            return
    if ss["compte"] not in reglages.comptes:  # compte retiré des réglages entre-temps
        sessions.fermer(ss.get("jeton"))
        ss.clear()
        st.rerun()
    if time.time() - ss.get("derniere_activite", 0) > duree:
        JOURNAL.info("session expirée : compte %s", ss["compte"])
        sessions.fermer(ss.get("jeton"))
        ss.clear()
        st.info(f"Session fermée après {reglages.session_minutes} minutes sans activité : reconnectez-vous.")
        page_connexion(reglages, sessions, p_eff)
        return
    ss["derniere_activite"] = time.time()
    sessions.toucher(ss.get("jeton"))

    auteur = ss["compte"]
    barre_laterale(auteur, sessions, p_eff)
    base = BaseAdmin(reglages.connexion, f"{reglages.fichier} (section [sqlserver_admin])")
    page = ss.get("page", "liste")
    try:
        if page == "formulaire":
            page_formulaire(base, p, auteur)
        elif page == "enregistre":
            page_enregistre()
        elif page == "journal":
            page_journal(base)
        elif page == "reglages":
            page_reglages(p, p_eff, valeurs_tdb, version_tdb, avertissements_tdb, auteur, base)
        else:
            page_liste(base, p, auteur)
    except ErreurDonnees as e:
        afficher_erreur(e)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--empreinte", "-e"):
        sys.exit(commande_empreinte())
    if _sous_streamlit():
        interface()
    else:
        print(__doc__)
        sys.exit(2)