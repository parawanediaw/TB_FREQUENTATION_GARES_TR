"""
Tableau de bord TER Sénégal — Fréquentation des gares · Suivi des trains · Serpent de charge

    Lancement :  streamlit run app.py
    Réglages  :  parametres.toml (mode réel ou démonstration, horaires, événements, zones)
                 .streamlit/secrets.toml (identifiants SQL Server)
                 sql/*.sql (requêtes qui décrivent les tables ; sql/5_evenements.sql lit la table des événements)
"""
from __future__ import annotations

import base64
import hashlib
import html as _html
import io
import json
import logging
import math
import os
import re
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass
from statistics import median
from datetime import date, datetime, time as dtime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
from streamlit.errors import StreamlitAPIException

from donnees import ErreurDonnees, SourceDemo, SourceSQL, image_evenement
from gtfs import circulations, construire_reseau
from parametres import (CODE_EVENEMENT, REAFFICHES_MAX, ErreurParametres, Parametres, charger_parametres, jeton_reglages_tdb,
                        probleme_version_streamlit)

try:
    PARAM = charger_parametres()
    ERREUR_PARAMETRES = None
except ErreurParametres as _e:  # réglage invalide : la page l'affiche au lieu de planter
    PARAM, ERREUR_PARAMETRES = Parametres(), str(_e)

REEL = PARAM.mode == "reel" and ERREUR_PARAMETRES is None

st.set_page_config(
    page_title="Pilotage opérationnel TER Dakar–AIBD",
    page_icon="🚆",
    layout="wide",
    initial_sidebar_state="collapsed",
)
if probleme_version_streamlit():  # Streamlit trop ancien : message clair plutôt qu'une erreur Python plus loin
    st.error(probleme_version_streamlit())
    st.stop()

ASSETS = Path(__file__).parent / "assets"
STATIC = Path(__file__).parent / "static"
RAFRAICHISSEMENT = f"{PARAM.rafraichissement_secondes if REEL else 30}s"  # rafraîchissement automatique de la page
ACCELERATION = 1 if REEL else 10  # démonstration : trains 10 × plus rapides ; mode réel : horaires GTFS, temps réel

# Polices et carte servies par l'application (dossier static/) quand elles y sont : aucun accès Internet
# n'est alors nécessaire. Sinon (ou dans l'aperçu navigateur), elles viennent des sites publics.
_LOCAL = sys.platform != "emscripten"
POLICE_CSS = ((STATIC / "polices" / "polices.css").read_text(encoding="utf-8")
              if _LOCAL and (STATIC / "polices" / "polices.css").exists() else
              "@import url('https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap');")
LEAFLET = ("app/static/leaflet" if _LOCAL and (STATIC / "leaflet" / "leaflet.js").exists()
           else "https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist")

# ═══════════════════════════════ Réseau ═══════════════════════════════
# (gare, point kilométrique depuis Dakar)
GARES = [
    ("Dakar", 0), ("Thiaroye", 10), ("Rufisque", 17), ("Pikine", 25),
    ("Diamniadio", 42), ("AIBD", 55),
]
NOMS = [n for n, _ in GARES]
PKS = [k for _, k in GARES]

# Tracé simplifié de la voie, de Dakar vers l'AIBD (lat, lon)
TRACE = [
    (14.6732, -17.4293), (14.6830, -17.4370), (14.6925, -17.4418), (14.7040, -17.4378),
    (14.7165, -17.4318), (14.7262, -17.4262), (14.7348, -17.4185), (14.7442, -17.4058),
    (14.7520, -17.3928), (14.7558, -17.3800), (14.7575, -17.3655), (14.7600, -17.3545),
    (14.7612, -17.3430), (14.7578, -17.3310), (14.7512, -17.3205), (14.7440, -17.3080),
    (14.7360, -17.2960), (14.7275, -17.2840), (14.7210, -17.2745), (14.7140, -17.2600),
    (14.7075, -17.2440), (14.7040, -17.2290), (14.7080, -17.2120), (14.7150, -17.1980),
    (14.7205, -17.1840), (14.7160, -17.1650), (14.7070, -17.1460), (14.6960, -17.1250),
    (14.6850, -17.1040), (14.6760, -17.0880), (14.6710, -17.0760),
]
OCEAN = [14.692, -17.362]  # position de l'étiquette « Océan Atlantique »

LIGNES = ["Toutes les lignes", "Dakar → AIBD", "AIBD → Dakar"]


# ═══════════════════════════════ Données ═══════════════════════════════
# Modèle de démonstration cohérent : tous les chiffres affichés en découlent.
# À remplacer par vos sources (GTFS-RT pour les trains, billettique / GTFS pour les validations).
PARC_RAMES = PARAM.parc_rames    # rames disponibles (parametres.toml)
CAPACITE_RAME = PARAM.capacite_rame  # places par rame (parametres.toml)
V_COMMERCIALE = 75             # km/h, arrêts compris
# Horaires (ouverture, fermeture) par jour, lundi → dimanche : lus dans parametres.toml
HORAIRES_NORMAUX = list(PARAM.horaires_normaux)
FERMETURE_MAX = 30             # fin de service d'un événement au plus tard : 26 = 02h le lendemain, 30 = 06h
CROISSANCE = 1.08              # croissance annuelle de la fréquentation simulée (2026 vs 2025)

# (id, couleur, écart en minutes) — trains répartis régulièrement sur l'aller-retour
TRAINS = [("T1", "#0A72FA", 2), ("T2", "#05B079", 0), ("T3", "#FDA800", 3),
          ("T4", "#8429F8", 0), ("T5", "#F20C6F", 0), ("T6", "#0EA5B7", 0)]

# Validations d'un jour ouvré type : gare → (volume journalier d'entrées = de sorties, profil horaire)
VOLUMES = {"Dakar": (10500, "centre"), "Thiaroye": (6800, "peripherie"), "Rufisque": (6200, "peripherie"),
           "Pikine": (5900, "peripherie"), "Diamniadio": (4600, "pole"), "AIBD": (2400, "aeroport")}
ZONES_DEMO = {"Zone Dakar": ["Dakar"], "Zone Pikine": ["Thiaroye", "Pikine"],
              "Zone Rufisque": ["Rufisque", "Diamniadio"], "Zone AIBD": ["AIBD"]}
JOUR_FACTEUR = [1, 1, 1, 1, 1.03, .78, .6]  # lundi → dimanche

# Événements de démonstration (en mode réel, ils viennent de la table ref_evenements).
# image, embleme : noms de fichiers (ici ceux de assets/evenements/), comme dans la table.
# hausse : effet simulé par gare ; jours : poids des jours de la semaine pendant l'événement ;
# soir : heure du pic du soir ajouté par l'événement (sessions sportives, concerts).
EVENEMENTS_DEMO = [
    dict(code="JOJ2026", libelle="JOJ Dakar 2026", libelle_court="JOJ", categorie="sport",
         date_debut=date(2026, 10, 31), date_fin=date(2026, 11, 13), gares="", heure_ouverture=5, heure_fermeture=24,
         objectif=0, image="joj2026_banniere.png", embleme="joj2026_embleme.png",
         hausse={"Dakar": 1.3, "Thiaroye": 1.15, "Rufisque": 1.2, "Pikine": 1.15, "Diamniadio": 1.9, "AIBD": 1.6},
         jours=[1, 1, 1, 1, 1.05, 1.02, .95], soir=21),
    dict(code="FDM2027", libelle="Festival Diamniadio Musiques", libelle_court="Festival", categorie="culture",
         date_debut=date(2027, 1, 13), date_fin=date(2027, 1, 17), gares="Diamniadio", heure_ouverture=5, heure_fermeture=24,
         objectif=0, image="fdm2027_banniere.png", embleme="",
         hausse={"Dakar": 1.12, "Thiaroye": 1.05, "Rufisque": 1.1, "Pikine": 1.05, "Diamniadio": 2.1, "AIBD": 1.03},
         jours=[1, 1, 1, 1, 1.08, 1.0, .85], soir=22.5),
    dict(code="CONCERT_ARENA_20261205", libelle="Concert Dakar Arena", libelle_court="Concert", categorie="culture",
         date_debut=date(2026, 12, 5), date_fin=date(2026, 12, 5), gares="Diamniadio", heure_ouverture=5, heure_fermeture=24,
         objectif=0, image="", embleme="",
         hausse={"Dakar": 1.08, "Thiaroye": 1.03, "Rufisque": 1.06, "Pikine": 1.04, "Diamniadio": 1.85, "AIBD": 1.02},
         jours=[1, 1, 1, 1, 1, 1.05, 1], soir=22),
]


def _gauss(h, m, s):
    return math.exp(-((h - m) / s) ** 2)


def _evenement_demo(jour: date) -> dict | None:
    """Événement de démonstration en cours ce jour-là (None si aucun)."""
    for e in EVENEMENTS_DEMO:
        if e["date_debut"] <= jour <= e["date_fin"]:
            return e
    return None


def _profil_brut(type_, sens, h, soir):
    m, s, c = _gauss(h, 7.5, 1.3), _gauss(h, 18, 1.6), .32 * _gauss(h, 13, 3.2) + .05
    if type_ == "aeroport":
        v = _gauss(h, 14, 5) + .1
    elif type_ == "pole":
        v = .75 * m + .75 * s + c
    else:  # banlieue : on part le matin, on rentre le soir ; centre (Dakar) : l'inverse
        a, b = (1, .4) if (type_ == "peripherie") == (sens == "e") else (.4, 1)
        v = a * m + b * s + c
    return v + (.35 * _gauss(h, soir, 1.6) if soir else 0)  # événement : pic du soir


@lru_cache(maxsize=None)
def profil(type_: str, sens: str, ouv: int, ferm: int, soir: float = 0) -> tuple:
    v = [_profil_brut(type_, sens, h, soir) if ouv <= h < ferm else 0.0 for h in range(24)]
    return tuple(x / sum(v) for x in v)


def _bruit(*cles) -> float:
    """Écart journalier déterministe (± 8 %) entre le réel et la semaine type."""
    n = int(hashlib.md5("|".join(map(str, cles)).encode()).hexdigest()[:8], 16)
    return .92 + .16 * n / 0xFFFFFFFF


def base_h(gare: str, jour: date, h: int, sens: str) -> float:
    """Semaine type (normale, ou pendant un événement) : validations pendant l'heure h (« e » = entrées, « s » = sorties)."""
    vol, type_ = VOLUMES[gare]
    js, e = jour.weekday(), _evenement_demo(jour)
    if e:
        return (vol * e["hausse"].get(gare, 1) * e["jours"][js]
                * profil(type_, sens, e["heure_ouverture"], e["heure_fermeture"], e["soir"])[h])
    return vol * JOUR_FACTEUR[js] * profil(type_, sens, *HORAIRES_NORMAUX[js])[h]


def attendu_h(gare: str, jour: date, h: int, sens: str) -> float:
    """Valeur attendue un jour donné (sert de prévision) : semaine type, effet de l'événement compris,
    corrigée de la croissance annuelle."""
    return base_h(gare, jour, h, sens) / CROISSANCE ** (2026 - jour.year)


def flux_h(gare: str, jour: date, h: int, sens: str) -> float:
    """Validations réelles pendant l'heure h du jour donné."""
    return attendu_h(gare, jour, h, sens) * _bruit(jour.isoformat(), gare, h, sens)


def _heures_sim(ts: float) -> float:
    return ts * ACCELERATION / 3600


def etat_train(phase: float, ts: float) -> tuple[float, int]:
    """Position (pk) et sens d'un train : aller-retour continu à vitesse commerciale (même calcul que la carte)."""
    L = PKS[-1]
    u = (_heures_sim(ts) * V_COMMERCIALE + phase) % (2 * L)
    return (u, 1) if u < L else (2 * L - u, -1)


def decrire_position(pk: float, sens: int) -> tuple[str, str]:
    devant = [n for n, k in GARES if (k > pk + 1e-6 if sens > 0 else k < pk - 1e-6)]
    derriere = [n for n, k in GARES if (k <= pk + 1e-6 if sens > 0 else k >= pk - 1e-6)]
    prochain = (devant[0] if sens > 0 else devant[-1]) if devant else NOMS[-1 if sens > 0 else 0]
    nom, k = min(GARES, key=lambda g: abs(g[1] - pk))
    if abs(k - pk) < .8:
        return nom, prochain
    return f"Entre {derriere[-1] if sens > 0 else derriere[0]} et {prochain}", prochain


@st.cache_data(ttl=3600, show_spinner=False, max_entries=4)
def d_gtfs_jour(cle: str, jour_iso: str) -> pd.DataFrame:
    """Horaires GTFS d'une date de service : relus une fois par heure (ils changent rarement)."""
    return source().gtfs(date.fromisoformat(jour_iso))


RESEAU_DEMO = dict(gares=list(GARES), trace=list(TRACE), geo=True)


def appliquer_reseau(reseau: dict) -> None:
    """Remplace la ligne de démonstration (6 gares) par la ligne réelle : toutes les pages de trains
    (carte, schéma de ligne, serpent de charge) utilisent alors les gares de Ref_Gares."""
    global GARES, NOMS, PKS, TRACE, CUMUL
    GARES = [(g, k) for g, k in reseau["gares"]]
    NOMS, PKS = [g for g, _ in GARES], [k for _, k in GARES]
    if reseau.get("trace"):
        TRACE = [tuple(p) for p in reseau["trace"]]
    CUMUL = _cumul()


def charger_donnees() -> dict:
    """Trains en ligne. Mode réel : horaires théoriques GTFS (veille + jour, pour les trains après minuit),
    positions interpolées à l'instant présent, retard simulé ; mode démonstration : modèle de rotation."""
    maj = maintenant()
    if REEL:
        cle = PARAM.signature()
        jours = [maj.date() - timedelta(days=1), maj.date()]
        horaires_df = pd.concat([d_gtfs_jour(cle, j.isoformat()).assign(service_date=j) for j in jours],
                                ignore_index=True)
        reseau = construire_reseau(d_gares(cle), horaires_df)
        appliquer_reseau(reseau)
        d = circulations(horaires_df, maj, reseau, retard_max=PARAM.retard_simule_max)
        d.update(maj=maj, ts=maj.timestamp(), geo=reseau["geo"], nb_gtfs=horaires_df["trip_id"].nunique())
        return d
    ts, L = maj.timestamp(), PKS[-1]
    trains = []
    for k, (tid, couleur, ecart) in enumerate(TRAINS):
        phase = 5 + k * 2 * L / len(TRAINS)
        pk, sens = etat_train(phase, ts)
        position, prochain = decrire_position(pk, sens)
        d = min(abs(g - pk) for g in PKS)
        trains.append(dict(id=tid, couleur=couleur, phase=phase, pk=pk, sens=sens, position=position,
                           prochain=prochain, ecart=ecart, vitesse=int(min(110, 40 + 25 * d) // 5 * 5)))
    return dict(trains=trains, a_venir=[], departures=[], non_associes=[], maj=maj, ts=ts)


def prochain_depart(d: dict) -> tuple[datetime, str]:
    """Prochain départ théorique de Dakar, calculé à partir du GTFS en mode réel."""
    if REEL:
        futurs = [x for x in d.get("departures", []) if x["direction"] > 0 and x["datetime"] >= d["maj"]]
        candidats = [x for x in futurs if x.get("origine") == NOMS[0]] or futurs
        if candidats:
            x = min(candidats, key=lambda z: z["datetime"])
            num = re.findall(r"\d{2,}", x["id"])
            return x["datetime"], (num[-1] if num else x["id"][-8:])
        return d["maj"], "Aucun départ"
    L = PKS[-1]
    attente = []
    for t in d["trains"]:
        u = (_heures_sim(d["ts"]) * V_COMMERCIALE + t["phase"]) % (2 * L)
        attente.append(((2 * L - u) % (2 * L) / V_COMMERCIALE * 3600 / ACCELERATION, t["id"]))
    s, tid = min(attente)
    return d["maj"] + timedelta(seconds=s), tid


def frequence(departs=None, maj=None, sens=1) -> float:
    """Nombre de départs théoriques par heure et par sens (GTFS), sinon modèle démo.
    En démonstration, il n'y a pas de départs GTFS : l'offre vient du modèle de rotation des trains."""
    if departs is not None and maj is not None and (REEL or departs):
        debut = maj - timedelta(hours=1)
        return float(sum(1 for x in departs if x["direction"] == sens and debut <= x["datetime"] <= maj))
    return len(TRAINS) * V_COMMERCIALE / (2 * PKS[-1])


def charge_reseau(maj: datetime, b: dict | None = None, d: dict | None = None) -> dict:
    """Charge estimée à partir des validations du dernier lot et de l'offre GTFS.
    En mode réel, les validations sont espacées de 30 min : on affiche le dernier lot reçu,
    jamais une prétendue mesure instantanée.
    """
    n = len(NOMS)
    if REEL:
        m60 = (b or {}).get("F", {}).get("m60", {})
        E = [float(m60.get(g, {}).get("E", 0)) for g in NOMS]
        S = [float(m60.get(g, {}).get("S", 0)) for g in NOMS]
    else:
        E = [flux_h(g, maj.date(), maj.hour, "e") for g in NOMS]
        S = [flux_h(g, maj.date(), maj.hour, "s") for g in NOMS]
    aller, retour = [0.0] * (n - 1), [0.0] * (n - 1)
    if sum(E) >= 1 and sum(S) >= 1:
        cible = [x * sum(E) / sum(S) for x in S]
        M = [[E[o] * cible[k] if o != k else 0.0 for k in range(n)] for o in range(n)]
        for _ in range(40):
            for o in range(n):
                r = sum(M[o]); M[o] = [x * E[o] / r if r else 0.0 for x in M[o]]
            for k in range(n):
                c = sum(M[o][k] for o in range(n))
                for o in range(n): M[o][k] = M[o][k] * cible[k] / c if c else 0.0
        for i in range(n - 1):
            aller[i] = sum(M[o][k] for o in range(i + 1) for k in range(i + 1, n))
            retour[i] = sum(M[o][k] for o in range(i + 1, n) for k in range(i + 1))
    departs = (d or {}).get("departures")
    # Aligner l'offre GTFS sur la même fenêtre temporelle que les validations reçues.
    reference = (b or {}).get("t_ref") or maj
    fa, fr = frequence(departs, reference, 1), frequence(departs, reference, -1)
    offre_a, offre_r = fa * CAPACITE_RAME, fr * CAPACITE_RAME
    return dict(E=E, S=S, aller=aller, retour=retour, freq=(fa + fr) / 2,
                pct_a=[v / offre_a * 100 if offre_a else 0 for v in aller],
                pct_r=[v / offre_r * 100 if offre_r else 0 for v in retour],
                freq_a=fa, freq_r=fr, reference=reference,
                fraicheur=(b or {}).get("der"), stale=(b or {}).get("en_retard", False))


def charge_train(t: dict, ch: dict) -> tuple[float, float]:
    """Voyageurs à bord estimés d'un train = flux du tronçon parcouru / fréquence."""
    i = min(int(pk_vers_idx(t["pk"])), len(GARES) - 2)
    freq_sens = (ch.get("freq_a", ch["freq"]) if t["sens"] > 0 else ch.get("freq_r", ch["freq"])) or 1
    voy = (ch["aller"] if t["sens"] > 0 else ch["retour"])[i] / freq_sens
    return voy, voy / CAPACITE_RAME * 100


# ═══════════════════════════════ Logique ═══════════════════════════════
def ligne(t): return "Dakar → AIBD" if t["sens"] > 0 else "AIBD → Dakar"
SEUIL_RETARD = 3  # minutes : en dessous, un train est compté « à l'heure » (tolérance usuelle de ponctualité)
def statut(t): return ("En retard", "retard") if t["ecart"] >= SEUIL_RETARD else ("À l'heure", "heure")
def ecart_txt(t): return f"+{t['ecart']} min" if t["ecart"] > 0 else f"{t['ecart']} min"


def passage_gare(t: dict, g: int) -> float | None:
    """Minutes avant le passage du train t à la gare d'indice g (0 = à quai) ; None si la gare est derrière lui
    ou s'il ne la dessert pas. Mode réel : points de passage GTFS (retard simulé compris) ;
    démonstration : distance à vitesse commerciale (minutes simulées)."""
    pk_g = PKS[g]
    if abs(t["pk"] - pk_g) < .15:
        return 0.0
    wp = t.get("wp")
    if wp:
        return next((sec / 60 for sec, k in wp if abs(k - pk_g) < .05 and sec >= 0), None)
    if (pk_g - t["pk"]) * t["sens"] <= 0:
        return None
    return abs(pk_g - t["pk"]) / V_COMMERCIALE * 60


def dans_txt(m: float) -> str:
    return "à quai" if m < .5 else f"dans {max(1, round(m))} min"


def pk_vers_idx(pk: float) -> float:
    """Point kilométrique → indice fractionnaire de gare (0 = Dakar … 5 = AIBD)."""
    for i in range(len(PKS) - 1):
        a, b = PKS[i], PKS[i + 1]
        if pk <= b or i == len(PKS) - 2:
            return i + max(0.0, min(1.0, (pk - a) / (b - a)))
    return 0.0


def etats_troncons(t) -> list[str]:
    """État de chaque tronçon gare i → i+1 pour un train : parcouru, en cours ou à venir."""
    q, n = NOMS.index(t["prochain"]), len(GARES) - 1
    if t["sens"] > 0:
        return ["fait" if i < q - 1 else "cours" if i == q - 1 else "avenir" for i in range(n)]
    return ["fait" if i > q else "cours" if i == q else "avenir" for i in range(n)]


def etat_gare(i: int, t) -> str:
    q = NOMS.index(t["prochain"])
    if i == q:
        return "prochain"
    return "fait" if (i < q if t["sens"] > 0 else i > q) else "avenir"


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", s).strip()


def filtrer(trains, ligne_choisie: str, recherche: str):
    res = [t for t in trains if ligne_choisie == LIGNES[0] or ligne(t) == ligne_choisie]
    q = _norm(recherche or "")
    if q:
        res = [t for t in res if q in _norm(" ".join([t["id"], ligne(t), t["position"], t["prochain"]]))]
    return res


# — Géométrie de la carte —
def _cumul():
    c = [0.0]
    for (a1, o1), (a2, o2) in zip(TRACE, TRACE[1:]):
        c.append(c[-1] + math.hypot(a2 - a1, (o2 - o1) * math.cos(math.radians(a1))))
    return c


CUMUL = _cumul()


def _dist(pk: float) -> float:
    return max(0.0, min(1.0, pk / PKS[-1])) * CUMUL[-1]


def point_pk(pk: float) -> list[float]:
    d = _dist(pk)
    for i in range(1, len(TRACE)):
        if d <= CUMUL[i] or i == len(TRACE) - 1:
            r = (d - CUMUL[i - 1]) / ((CUMUL[i] - CUMUL[i - 1]) or 1)
            (a1, o1), (a2, o2) = TRACE[i - 1], TRACE[i]
            return [round(a1 + (a2 - a1) * r, 6), round(o1 + (o2 - o1) * r, 6)]
    return list(TRACE[-1])


def sous_trace(pk_a: float, pk_b: float):
    da, db = _dist(pk_a), _dist(pk_b)
    milieu = [list(p) for p, c in zip(TRACE, CUMUL) if da < c < db]
    return [point_pk(pk_a), *milieu, point_pk(pk_b)]


# ═══════════════════════════════ Rendu ═══════════════════════════════
VERT, BLEU, ROUGE = "#17A97B", "#1E87FC", "#7D142F"
TRONCON_LIGNE = {"fait": VERT, "cours": BLEU, "avenir": "#B4C7DF"}
TRONCON_CARTE = {"fait": "#13A574", "cours": "#1A7FF5", "avenir": "#87A6CF"}
JOURS = ["Lun.", "Mar.", "Mer.", "Jeu.", "Ven.", "Sam.", "Dim."]
MOIS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]

P_TRAIN = ("M12 2c-4 0-8 .5-8 4v9.5C4 17.43 5.57 19 7.5 19L6 20.5v.5h2.23l2-2H14l2 2h2v-.5L16.5 19c1.93 0 "
           "3.5-1.57 3.5-3.5V6c0-3.5-3.58-4-8-4zM7.5 17c-.83 0-1.5-.67-1.5-1.5S6.67 14 7.5 14s1.5.67 1.5 1.5S8.33 "
           "17 7.5 17zm3.5-7H6V6h5v4zm2 0V6h5v4h-5zm3.5 7c-.83 0-1.5-.67-1.5-1.5s.67-1.5 1.5-1.5 1.5.67 1.5 "
           "1.5-.67 1.5-1.5 1.5z")
P_AVION = "M21 16v-2l-8-5V3.5c0-.83-.67-1.5-1.5-1.5S10 2.67 10 3.5V9l-8 5v2l8-2.5V19l-2 1.5V22l3.5-1 3.5 1v-1.5L13 19v-5.5l8 2.5z"
P_REGLAGES = ("M19.14 12.94c.04-.3.06-.61.06-.94 0-.32-.02-.64-.07-.94l2.03-1.58a.49.49 0 0 0 .12-.61l-1.92-3.32a.49.49 "
              "0 0 0-.59-.22l-2.39.96c-.5-.38-1.03-.7-1.62-.94l-.36-2.54a.48.48 0 0 0-.48-.41h-3.84c-.24 0-.43.17-.47.41l"
              "-.36 2.54c-.59.24-1.13.57-1.62.94l-2.39-.96a.48.48 0 0 0-.59.22L2.74 8.87c-.12.21-.08.47.12.61l2.03 1.58c"
              "-.05.3-.09.63-.09.94s.02.64.07.94l-2.03 1.58a.49.49 0 0 0-.12.61l1.92 3.32c.12.22.37.29.59.22l2.39-.96c.5"
              ".38 1.03.7 1.62.94l.36 2.54c.05.24.24.41.48.41h3.84c.24 0 .44-.17.47-.41l.36-2.54c.59-.24 1.13-.56 1.62-"
              ".94l2.39.96c.22.08.47 0 .59-.22l1.92-3.32c.12-.22.07-.47-.12-.61l-2.01-1.58zM12 15.6c-1.98 0-3.6-1.62-"
              "3.6-3.6s1.62-3.6 3.6-3.6 3.6 1.62 3.6 3.6-1.62 3.6-3.6 3.6z")
P_GROUPE = ("M16 11c1.66 0 2.99-1.34 2.99-3S17.66 5 16 5c-1.66 0-3 1.34-3 3s1.34 3 3 3zm-8 0c1.66 0 2.99-1.34 2.99-3S9.66 "
            "5 8 5C6.34 5 5 6.34 5 8s1.34 3 3 3zm0 2c-2.33 0-7 1.17-7 3.5V19h14v-2.5c0-2.33-4.67-3.5-7-3.5zm8 0c-.29 "
            "0-.62.02-.97.05 1.16.84 1.97 1.97 1.97 3.45V19h6v-2.5c0-2.33-4.67-3.5-7-3.5z")


def _svg(inner: str, trait: float | None = None) -> str:
    if trait is None:
        return f'<svg viewBox="0 0 24 24" fill="currentColor">{inner}</svg>'
    return (f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="{trait}" '
            f'stroke-linecap="round" stroke-linejoin="round">{inner}</svg>')


ICO = {
    "train": _svg(f'<path d="{P_TRAIN}"/>'),
    "avion": f'<svg viewBox="0 0 24 24" fill="currentColor" style="transform:rotate(45deg)"><path d="{P_AVION}"/></svg>',
    "accueil": _svg('<path d="M10 20v-6h4v6h5v-8h3L12 3 2 12h3v8z"/>'),
    "groupe": _svg(f'<path d="{P_GROUPE}"/>'),
    "reseau": _svg('<circle cx="12" cy="5.2" r="2.6"/><circle cx="5" cy="18.2" r="2.6"/><circle cx="19" cy="18.2" r="2.6"/>'
                   '<path d="M10.8 7.6 6.3 15.8M13.2 7.6l4.5 8.2M7.7 18.2h8.6"/>', 2.1),
    "reglages": _svg(f'<path d="{P_REGLAGES}"/>'),
    "reveil": _svg('<circle cx="12" cy="13" r="8"/><path d="M12 9v4l2 2"/><path d="M5 3 2 6"/><path d="m22 6-3-3"/>'
                   '<path d="M6.38 18.7 4 21"/><path d="M17.64 18.67 20 21"/>', 2.2),
    "sirene": ('<svg viewBox="0 0 24 24"><path fill="currentColor" d="M5.8 18v-6.2a6.2 6.2 0 0 1 12.4 0V18z"/>'
               '<rect x="3.6" y="18.4" width="16.8" height="3.6" rx="1.4" fill="currentColor"/>'
               '<path d="M12 8.4v4.4" stroke="#fff" stroke-width="2.1" stroke-linecap="round"/>'
               '<circle cx="12" cy="15.5" r="1.2" fill="#fff"/></svg>'),
    "depart": _svg('<path d="M21 7.5V6a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h3.5"/><path d="M16 2v4"/>'
                   '<path d="M8 2v4"/><path d="M3 10h5"/><path d="M17.5 17.5 16 16.3V14"/><circle cx="16" cy="16" r="6"/>', 2.1),
    "haut": _svg('<path d="m5 12 7-7 7 7"/><path d="M12 19V5"/>', 2.6),
    "bas": _svg('<path d="M12 5v14"/><path d="m19 12-7 7-7-7"/>', 2.6),
    "horloge": _svg('<circle cx="12" cy="12" r="9.5"/><path d="M12 6.5V12l3.5 2"/>', 2.2),
    "soleil": _svg('<circle cx="12" cy="12" r="4.2"/><path d="M12 2v2.2M12 19.8V22M4.93 4.93l1.55 1.55M17.52 17.52l1.55 1.55'
                   'M2 12h2.2M19.8 12H22M4.93 19.07l1.55-1.55M17.52 6.48l1.55-1.55"/>', 2),
    "chevron": _svg('<path d="m9 18 6-6-6-6"/>', 2.4),
    "tv": _svg('<rect x="2.5" y="4" width="19" height="13" rx="2"/><path d="M8 21h8M12 17v4"/>', 2.1),
    "entree": _svg('<path d="M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4"/><path d="m10 17 5-5-5-5"/><path d="M15 12H3"/>', 2.3),
    "sortie": _svg('<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="m16 17 5-5-5-5"/><path d="M21 12H9"/>', 2.3),
    "trophee": _svg('<path d="M8 21h8M12 16.5V21M7 4h10v5a5 5 0 0 1-10 0z"/><path d="M17 5.5h3V7a3 3 0 0 1-3 3M7 5.5H4V7a3 3 0 0 0 3 3"/>', 2),
    "pourcent": _svg('<path d="M19 5 5 19"/><circle cx="6.5" cy="6.5" r="2.5"/><circle cx="17.5" cy="17.5" r="2.5"/>', 2.4),
    "info": _svg('<path d="M12 17v-6M12 7.5h.01"/>', 2.8),
    "epingle": _svg('<path d="M12 21s7-6.2 7-11.5A7 7 0 0 0 5 9.5C5 14.8 12 21 12 21z"/><circle cx="12" cy="9.5" r="2.6"/>', 2.2),
    "plus": _svg('<path d="M12 5v14M5 12h14"/>', 3),
    "courbe": _svg('<path d="m3 17 6-6 4 4 8-8"/><path d="M15 7h6v6"/>', 2.4),
    "barres": _svg('<path d="M5 20V12M10 20V8M15 20v-6M20 20V4"/>', 2.6),
    "fleches": _svg('<path d="M4 8h13l-4-4M20 16H7l4 4"/>', 2.4),
    "ampoule": _svg('<path d="M9 18h6M10 21h4"/><path d="M12 3a6 6 0 0 0-3.6 10.8c.6.5 1 1.2 1 2V16h5.2v-.2c0-.8.4-1.5 1-2A6 6 0 0 0 12 3z"/>', 2),
    "croix": _svg('<path d="M6 6l12 12M18 6 6 18"/>', 2.8),
    "musique": _svg('<circle cx="6.5" cy="17.5" r="3"/><circle cx="17.5" cy="15.5" r="3"/><path d="M9.5 17.5V5.5l11-2v12"/>'
                    '<path d="M9.5 9.5l11-2"/>', 2),
    "calendrier": _svg('<rect x="3.5" y="5" width="17" height="15.5" rx="2.5"/><path d="M3.5 10h17M8 3v4M16 3v4"/>', 2),
    "main": _svg('<path d="M9 11V5.5a1.5 1.5 0 0 1 3 0V11"/><path d="M12 10.5V9a1.5 1.5 0 0 1 3 0v2"/>'
                 '<path d="M15 10.5a1.5 1.5 0 0 1 3 0V15a6 6 0 0 1-6 6h-1.2a6 6 0 0 1-4.6-2.2L3.6 15.6a1.6 1.6 0 0 1 2.3-2.2L9 15.5"/>', 1.9),
    "nuage": _svg('<path d="M12 2v2M4.93 4.93l1.41 1.41M20 12h2M19.07 4.93l-1.41 1.41"/><path d="M15.95 12.65A4 4 0 0 0 8.2 10.4"/>'
                   '<path d="M13 22H7a5 5 0 1 1 4.9-6H13a3 3 0 0 1 0 6Z"/>', 1.9),
}

CSS = POLICE_CSS + r"""

/* ── Habillage Streamlit ── */
#MainMenu, footer, header[data-testid="stHeader"], [data-testid="stToolbar"], [data-testid="stDecoration"],
[data-testid="stStatusWidget"], [data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"],
[data-testid="collapsedControl"], [data-testid="InputInstructions"] { display: none !important; }
html, body, .stApp, [data-testid="stAppViewContainer"], [data-testid="stMain"] { background: #F4F8FD !important; }
.stApp, .stApp input, .stApp button, .stApp textarea, [data-baseweb="popover"] li,
.stApp [data-testid="stMarkdownContainer"], .stApp [data-testid="stMarkdownContainer"] *, .stApp button p,
.stApp [data-baseweb="select"] * { font-family: 'Plus Jakarta Sans', system-ui, sans-serif !important; }
.stApp [data-testid="stMarkdownContainer"] { margin-bottom: 0 !important; }
.block-container, [data-testid="stMainBlockContainer"] { padding: 0 16px 28px 220px !important; max-width: none !important; }
[data-testid="stVerticalBlock"] { gap: 10px; }
[data-testid="stHorizontalBlock"] { gap: 16px !important; }
.element-container:has(.tb-fixe), [data-testid="stElementContainer"]:has(.tb-fixe) { position: absolute !important; }
[data-testid="stMarkdownContainer"] .tb-scope { line-height: 1.4; }
iframe { display: block; }
/* Actualisation sans voile. Pendant un recalcul (actualisation automatique ou clic), Streamlit marque ce qui va être
   remplacé (attribut data-stale) et le pâlit à 33 % dès que le recalcul dure plus d'une demi-seconde : c'est le
   « voile blanc ». Ici, tout reste net jusqu'à ce que la nouvelle version prenne sa place. */
[data-stale="true"] { opacity: 1 !important; transition: none !important; }

/* ── Barre latérale ── */
.tb-sidebar { position: fixed; top: 0; left: 0; bottom: 0; width: 110px; z-index: 1000; display: flex; flex-direction: column;
  padding: 16px 0 28px; background: #7D142F; box-shadow: 2px 0 14px rgba(60, 8, 22, .18); overflow: hidden; }
.tb-logo { display: flex; justify-content: center; }
.tb-logo img { display: block; }
.tb-logo-carte { box-sizing: border-box; width: 172px; padding: 9px 11px; border-radius: 12px; background: #FFFFFF; box-shadow: 0 2px 10px rgba(40, 4, 14, .28); }
.tb-logo-carte img { width: 100%; height: auto; }
.tb-nav { display: flex; flex-direction: column; gap: 7px; margin-top: 17px; padding-left: 6px; }
.tb-nav span { white-space: nowrap; overflow-wrap: normal; word-break: normal; }
.tb-nav div { display: flex; align-items: center; gap: 10px; min-height: 46px; padding: 0 2px 0 10px; border-radius: 9px 0 0 9px;
  color: #FBEEF1; font-size: 9.5px; font-weight: 500; line-height: 1.5; letter-spacing: -.005em; cursor: pointer; transition: background .15s; }
.tb-nav div:hover { background: rgba(255, 255, 255, .06); }
.tb-nav div.actif { background: #A3264A; color: #fff; }
.tb-nav svg { flex: none; width: 18px; height: 18px; color: #F5DCE3; }
.tb-nav .actif svg { color: #fff; }
.tb-logo-bas { margin-top: auto; }

/* ── En-tête ── */
.tb-header { position: relative; display: flex; align-items: center; height: 103px; margin: 0 -16px 4px -20px; padding-left: 23px;
  background: linear-gradient(90deg, #F8FBFF 0%, #F3F8FE 55%, #EBF4FE 100%); border-bottom: 1px solid #E3EBF5;
  box-shadow: 0 8px 18px -14px rgba(16, 42, 90, .25); overflow: hidden; }
.tb-h1 { font-size: 26px; font-weight: 800; color: #0B1F55; letter-spacing: -.02em; line-height: 1.15; white-space: nowrap; }
.tb-sous { margin-top: 8px; font-size: 14px; font-weight: 500; color: #1B3266; white-space: nowrap; }
.tb-live { flex: none; display: flex; flex-direction: column; gap: 9px; margin-left: 72px; padding-top: 6px; }
.tb-live-l { display: flex; align-items: center; gap: 10px; font-size: 11.5px; font-weight: 600; color: #0B1F55; white-space: nowrap; }
.tb-live-d { white-space: nowrap; }
.tb-live-l i { width: 8px; height: 8px; border-radius: 50%; background: #12B76A; box-shadow: 0 0 0 3px rgba(18, 183, 106, .16); }
.tb-live-d { display: flex; align-items: center; gap: 6px; font-size: 10px; color: #3D5585; }
.tb-live-d svg { width: 11px; height: 11px; }
.tb-banniere { flex: 0 1 auto; align-self: flex-end; width: auto; height: 98px; max-width: 48%; min-width: 0; margin: 0 20px 0 auto; object-fit: contain; object-position: right bottom; }

/* ── Cartes communes ── */
.tb-card { background: #fff; border: 1px solid #EBF1F8; border-radius: 12px;
  box-shadow: 0 1px 2px rgba(16, 42, 90, .04), 0 6px 18px rgba(16, 42, 90, .04); }
.tb-ct { font-size: 14px; font-weight: 700; color: #0B1F55; letter-spacing: -.005em; }
.tb-ct span { font-size: 11px; font-weight: 400; color: #22396E; }

/* ── Indicateurs ── */
.tb-kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
.tb-kpi { display: flex; align-items: flex-start; gap: 16px; min-height: 110px; padding: 8px 12px 14px 17px; }
.tb-kpi-ic { flex: none; display: grid; place-items: center; width: 48px; height: 48px; border-radius: 50%; }
.tb-kpi-ic svg { width: 25px; height: 25px; }
.tb-kpi-t { min-width: 0; padding-top: 8px; }
.tb-kpi-l { font-size: 12.5px; font-weight: 500; color: #0B1F55; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tb-kpi-l em { font-style: normal; font-weight: 400; color: #3D5585; }
@media (max-width: 1535px) {  /* barre latérale de 200 px : place un peu plus juste pour les titres des indicateurs */
  .tb-kpi { gap: 10px; } .tb-kpi-ic { width: 44px; height: 44px; } .tb-kpi-l { font-size: 11.5px; } }
.tb-kpi-v { margin: 9px 0; font-size: 25px; font-weight: 800; color: #0B1F55; letter-spacing: -.01em; line-height: 1.1; white-space: nowrap; }
.tb-kpi-d { display: flex; align-items: center; gap: 7px; font-size: 11.5px; color: #22396E; white-space: nowrap; }
.tb-kpi-d .dv { display: flex; align-items: center; gap: 7px; font-weight: 700; }
.tb-kpi-d svg { width: 13px; height: 13px; }

/* ── Ligne Dakar – AIBD ── */
.tb-ligne { padding: 9px 14px 15px; }
.tb-ligne-h { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; }
.tb-ligne-h small { font-size: 10.5px; color: #5B6E93; white-space: nowrap; }
.tb-ligne-h small b { color: #0B1F55; font-weight: 700; }
.tb-rail { position: relative; display: flex; justify-content: space-between; margin-top: 18px; }
.tb-rail-bar { position: absolute; left: 32px; right: 32px; top: 10px; height: 3px; border-radius: 3px; }
.tb-stop { position: relative; z-index: 1; display: flex; flex-direction: column; align-items: center; width: 64px; text-align: center; }
.tb-stop .pt { display: grid; place-items: center; height: 23px; }
.tb-stop .pt i { display: block; width: 13px; height: 13px; border-radius: 50%; background: #fff; border: 2px solid #A9BDD8; box-sizing: border-box; }
.tb-stop.fait .pt i { border-color: #17A97B; }
.tb-stop.prochain .pt i { width: 13px; height: 13px; border: 0; background: #7D142F; box-shadow: 0 0 0 3px rgba(125, 20, 47, .25); }
.tb-stop.prochain.heure .pt i { background: #12B76A; box-shadow: 0 0 0 3px rgba(18, 183, 106, .25); }
.tb-stop .pt b { display: grid; place-items: center; width: 23px; height: 23px; border-radius: 50%; background: #0D3B8C; color: #fff; }
.tb-stop .pt b svg { width: 13px; height: 13px; }
.tb-stop .nm { margin-top: 4px; font-size: 11.5px; color: #0B1F55; white-space: nowrap; }
.tb-stop.term .nm, .tb-stop.prochain .nm { font-weight: 700; }
.tb-stop .km { margin-top: 4px; font-size: 9.5px; color: #4A5F86; white-space: nowrap; }
.tb-rail.dense .tb-stop { width: 34px; }
.tb-rail.dense .tb-rail-bar { left: 17px; right: 17px; }
.tb-rail.dense .tb-stop.decale .nm { margin-top: 30px; }
.tb-rail.dense .tb-stop .nm { font-size: 11px; }

/* ── Tableau ── */
.st-key-tableau { padding: 12px 10px 8px; gap: 2px !important; background: #fff; border: 1px solid #EBF1F8; border-radius: 12px;
  box-shadow: 0 1px 2px rgba(16, 42, 90, .04), 0 6px 18px rgba(16, 42, 90, .04); }
.tb-tab-t { padding: 0 4px; }
table.tb-tab { width: 100%; margin: 12px 0 0 !important; border-collapse: collapse; table-layout: fixed; border: 0 !important; }
.tb-tab th { padding: 9px 8px !important; border: 0 !important; background: #F4F8FD; text-align: left; font-size: 11px; font-weight: 600; color: #0B2A73; }
.tb-tab th:first-child { border-radius: 8px 0 0 8px; padding-left: 10px !important; }
.tb-tab th:last-child { border-radius: 0 8px 8px 0; }
.tb-tab td { height: 34px; padding: 4px 8px !important; border: 0 !important; border-bottom: 1px solid #EAF0F7 !important;
  font-size: 11px; color: #0B1F55; line-height: 1.35; }
.tb-tab td:nth-child(5), .tb-tab td:nth-child(6), .tb-tab td:nth-child(7) { white-space: nowrap; }
.tb-tab td:first-child { padding-left: 10px !important; }
.tb-tab tr:hover td { background: #F9FBFE; }
.tb-tab .lg { font-weight: 600; }
.tb-tag { display: inline-grid; place-items: center; width: 40px; height: 22px; border-radius: 8px; color: #fff; font-size: 11.5px; font-weight: 700; }
.tb-ec { font-weight: 600; }
.tb-ec.retard { color: #7D142F; }
.tb-st { display: inline-flex; align-items: center; gap: 6px; height: 21px; padding: 0 13px 0 9px; border-radius: 11px; font-size: 10.5px; font-weight: 500; }
.tb-st svg { width: 11px; height: 11px; }
.tb-st.retard { background: #F6E5EA; color: #7D142F; }
.tb-st.heure { background: #E1F6EC; color: #0A9A62; }
.st-key-voir_tous { align-self: flex-end; width: auto !important; }
.st-key-voir_tous button { min-height: 0 !important; padding: 4px 6px !important; border: 0 !important; background: transparent !important;
  box-shadow: none !important; color: #0B63F3 !important; }
.st-key-voir_tous button p { font-size: 11.5px !important; font-weight: 500; }
.st-key-voir_tous button:hover { color: #084CC0 !important; text-decoration: underline; }

/* ── Panneau « Liste des trains » ── */
.st-key-panneau { padding: 14px 11px 14px 14px; gap: 12px !important; background: #fff; border: 1px solid #E8EFF8; border-radius: 14px;
  box-shadow: 0 1px 2px rgba(16, 42, 90, .04), 0 8px 24px rgba(16, 42, 90, .05); }
.tb-ptitle { padding-left: 4px; font-size: 18px; font-weight: 800; color: #000A3D; letter-spacing: -.01em; white-space: nowrap; }
:is(.st-key-filtre_ligne, .st-key-charge_ligne, .st-key-charge_train, .st-key-zone, .st-key-zone_evt) [data-baseweb="select"] > div { min-height: 34px !important; border: 1px solid #DCE6F2 !important; border-radius: 8px !important;
  background: #fff !important; box-shadow: 0 1px 3px rgba(16, 42, 90, .05); }
:is(.st-key-filtre_ligne, .st-key-charge_ligne, .st-key-charge_train, .st-key-zone, .st-key-zone_evt) [data-baseweb="select"] div { font-size: 11.5px !important; color: #0B1F55 !important; }
:is(.st-key-filtre_ligne, .st-key-charge_ligne, .st-key-charge_train, .st-key-zone, .st-key-zone_evt) svg { color: #0B1F55 !important; }
.st-key-recherche [data-baseweb="input"] { border: 1px solid #D9E6F3 !important; border-radius: 9px !important; background: #F1F6FC !important; }
.st-key-recherche [data-baseweb="base-input"] { background: transparent !important; }
.st-key-recherche input { height: 36px; padding-left: 36px !important; font-size: 12px !important; color: #0B1F55 !important;
  background: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%233F5F8A' stroke-width='2.3' stroke-linecap='round'%3E%3Ccircle cx='11' cy='11' r='7'/%3E%3Cpath d='m20 20-3.6-3.6'/%3E%3C/svg%3E") no-repeat 12px 50% / 15px !important; }
.st-key-recherche input::placeholder { color: #3F5F8A !important; opacity: 1; }
[class*="st-key-carte_"] { position: relative; gap: 0 !important; }
[class*="st-key-choix_"] { position: absolute !important; inset: 0; z-index: 5; width: auto !important; margin: 0 !important; }
[class*="st-key-choix_"] div, [class*="st-key-choix_"] button { width: 100% !important; height: 100% !important; }
[class*="st-key-choix_"] button { min-height: 0 !important; opacity: 0; cursor: pointer; }
.tb-tc { padding: 14px 14px 15px 11px; background: #fff; border: 1px solid #E3ECF6; border-radius: 11px;
  box-shadow: 0 1px 2px rgba(16, 42, 90, .03), 0 4px 12px rgba(16, 42, 90, .04); transition: border-color .15s, box-shadow .15s; }
[class*="st-key-carte_"]:hover .tb-tc { border-color: #C3D8F4; box-shadow: 0 6px 18px rgba(16, 42, 90, .08); }
[class*="st-key-carte_"]:focus-within .tb-tc { outline: 2px solid #8AB6F7; outline-offset: 1px; }
.tb-tc.sel { border-color: #8AB6F7; box-shadow: 0 0 0 3px rgba(27, 110, 243, .10); }
.tb-tc-h { display: flex; align-items: center; height: 30px; }
.tb-tc-b { flex: none; display: grid; place-items: center; width: 40px; height: 30px; border-radius: 8px; color: #fff; font-size: 13.5px; font-weight: 700;
  box-shadow: 0 2px 6px rgba(16, 42, 90, .12); }
.tb-tc-r { width: 104px; margin: 0 14px 0 18px; font-size: 12.5px; font-weight: 500; color: #0B1F55; white-space: nowrap; }
.tb-pill { flex: none; height: 19px; padding: 0 13px; border-radius: 10px; font-size: 10.5px; font-weight: 600; line-height: 19px; white-space: nowrap; }
.tb-pill.retard { background: #F6E5EA; color: #7D142F; }
.tb-pill.heure { background: #E1F6EC; color: #069A60; }
.tb-tc-c { display: grid; place-items: center; margin-left: auto; color: #0E67FD; }
.tb-tc-c svg { width: 15px; height: 15px; }
.tb-mini { position: relative; height: 12px; margin: 13px 35px 0 9px; }
.tb-mini .ln { position: absolute; left: 0; right: 0; top: 5px; height: 2px; border-radius: 2px; background: #DBE7F5; }
.tb-mini .f { position: absolute; top: 4.5px; height: 3px; border-radius: 3px; }
.tb-mini .d { position: absolute; top: 3px; width: 6px; height: 6px; margin-left: -3px; border-radius: 50%; background: #B8CBE2; }
.tb-mini .d.fait { background: #1D5FC4; }
.tb-mini .d.o { top: 2px; width: 8px; height: 8px; margin-left: -4px; background: #fff; border: 2px solid #17A97B; box-sizing: border-box; }
.tb-mini .m { position: absolute; top: 1px; width: 16px; height: 10px; margin-left: -8px; border-radius: 5px; background: #17A97B;
  border: 1.5px solid #fff; box-shadow: 0 1px 3px rgba(16, 42, 90, .3); box-sizing: border-box; }
.tb-tc-f { display: flex; align-items: center; gap: 9px; margin-top: 17px; padding-left: 5px; font-size: 10.5px; color: #1B3266; white-space: nowrap; overflow: hidden; }
.tb-tc-f .lab { margin-right: 9px; color: #22396E; }
.tb-tc-f i { font-style: normal; color: #C4D1E3; }
.tb-tc-f .retard { color: #7D142F; }
.tb-xl span { overflow-wrap: normal; word-break: normal; hyphens: none; }
@media (max-width: 1100px) { .tb-xl span { font-size: 9.5px; } }
@media (max-width: 1000px) { .tb-xl span { font-size: 9px; } }
.tb-vide { padding: 28px 8px; text-align: center; font-size: 12px; color: #5B6E93; }

/* ── Navigation latérale (boutons Streamlit superposés) ── */
.st-key-sidebar { position: fixed !important; top: 0; left: 0; bottom: 0; z-index: 1000; width: 200px !important; height: 100vh !important;
  box-sizing: border-box; padding: 18px 0 20px; gap: 6px !important; flex-wrap: nowrap !important; background: #7D142F; box-shadow: 2px 0 14px rgba(60, 8, 22, .18); overflow: hidden; }
.st-key-sidebar [data-testid="stElementContainer"]:has(.tb-logo-haut) { margin: 6px 0 18px; }
.st-key-sidebar [data-testid="stElementContainer"]:has(.tb-bas) { margin-top: auto; }
[class*="st-key-nav_"] { position: relative; width: auto !important; margin-left: 10px; gap: 0 !important; }
[class*="st-key-navbtn_"] { position: absolute !important; inset: 0; z-index: 5; width: auto !important; margin: 0 !important; }
[class*="st-key-navbtn_"] div, [class*="st-key-navbtn_"] button { width: 100% !important; height: 100% !important; }
[class*="st-key-navbtn_"] button { min-height: 0 !important; opacity: 0; cursor: pointer; }
.tb-navi { display: flex; align-items: center; gap: 12px; min-height: 44px; padding: 4px 8px 4px 14px; border-radius: 10px 0 0 10px;
  color: #FBEEF1; font-size: 13px; font-weight: 600; line-height: 1.3; transition: background .15s; }
.tb-navi span { white-space: normal; }
.tb-navi em { display: block; font-style: normal; font-size: 10.5px; font-weight: 500; color: #F0C7D2; }  /* dates d'un événement terminé */
.tb-navi.actif em { color: #FBE3EA; }
/* Menu long (onglets d'événements terminés) sur un écran peu haut : emblème masqué, puis entrées resserrées */
@media (max-height: 860px) { .st-key-sidebar:has([class*="st-key-nav_evt_"]) .tb-bas .tb-logo { display: none; } }
@media (max-height: 760px) {
  .st-key-sidebar:has([class*="st-key-nav_evt_"]) { gap: 2px !important; }
  .st-key-sidebar:has([class*="st-key-nav_evt_"]) .tb-navi { min-height: 38px; }
}
[class*="st-key-nav_"]:hover .tb-navi { background: rgba(255, 255, 255, .08); }
.tb-navi.actif, [class*="st-key-nav_"]:hover .tb-navi.actif { background: #A3264A; color: #fff; }
.tb-navi svg { flex: none; width: 20px; height: 20px; color: #F5DCE3; }
.tb-navi.actif svg { color: #fff; }
.tb-gtfs { display: flex; align-items: flex-start; gap: 9px; padding: 0 0 16px 24px; font-size: 11.5px; line-height: 1.45; color: #FBEEF1; }
.tb-gtfs i { flex: none; width: 8px; height: 8px; margin-top: 4px; border-radius: 50%; background: #12D483; box-shadow: 0 0 0 3px rgba(18, 212, 131, .2); }

/* ── Pages Fréquentation & Serpent de charge ── */
.tb-g { display: grid; gap: 10px; }
.tb-g4 { grid-template-columns: repeat(3, minmax(0, 1fr)) minmax(0, 1.5fr); }
.tb-g3 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
.tb-g2 { grid-template-columns: minmax(0, 1.75fr) minmax(0, 1fr); }
.tb-kpi-d { flex-wrap: wrap; row-gap: 2px; }
.tb-kpi-t { flex: 1 1 auto; }
.tb-top-b > div { flex: 1; min-width: 0; }
.tb-top-l { white-space: nowrap; line-height: 1.6; }
:is(.st-key-aff_mode, .st-key-aff_periode, .st-key-vue_charge) button { white-space: nowrap; flex: none !important; width: auto !important; }
:is(.st-key-aff_mode, .st-key-aff_periode, .st-key-vue_charge) button p { white-space: nowrap; overflow: visible !important; text-overflow: clip !important; }
.tb-kpi-d .sm { font-size: 10px; color: #4A5F86; white-space: normal; min-width: 0; }
.tb-pad { padding: 12px 16px 14px; }
.tb-ch { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.tb-leg { display: flex; align-items: center; gap: 8px; }
.tb-leg span { display: flex; align-items: center; gap: 7px; padding: 4px 11px; border-radius: 8px; background: #F4F8FD; font-size: 10.5px; color: #0B1F55; }
.tb-leg i { width: 8px; height: 8px; border-radius: 50%; }
.tb-top { padding: 11px 14px 12px; }
.tb-top-h { display: flex; align-items: center; gap: 8px; font-size: 12.5px; font-weight: 700; color: #0B1F55; }
.tb-top-h svg { width: 17px; height: 17px; color: #E9A800; }
.tb-top-b { display: flex; align-items: center; gap: 14px; margin-top: 10px; flex-wrap: wrap; }
.tb-top-b img { width: 84px; height: 66px; border-radius: 7px; object-fit: cover; }
.tb-top-n { font-size: 15px; font-weight: 800; color: #0B1F55; }
.tb-top-l { margin-top: 2px; font-size: 11.5px; color: #22396E; }
.tb-top-l b { font-size: 14px; font-weight: 700; color: #0B1F55; }
.tb-badge { align-self: flex-start; padding: 3px 10px; border-radius: 9px; background: #E1F6EC; color: #0A9A62; font-size: 10px; font-weight: 600; white-space: nowrap; }
.tb-rang { display: inline-grid; place-items: center; width: 21px; height: 21px; border-radius: 50%; color: #fff; font-size: 11px; font-weight: 800; }
.tb-barre { position: relative; display: block; height: 7px; border-radius: 4px; background: #E6EEF7; overflow: hidden; }
.tb-barre > span { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 4px; }
.tb-donut { position: relative; width: 150px; height: 150px; margin: 14px auto 12px; }
.tb-donut svg { position: absolute; inset: 0; width: 100%; height: 100%; }
.tb-donut div { position: absolute; inset: 0; display: grid; place-content: center; text-align: center; }
.tb-donut b { font-size: 20px; font-weight: 800; color: #0B1F55; }
.tb-donut small { font-size: 10.5px; color: #4A5F86; }
.tb-dl { display: grid; gap: 7px; padding: 0 8px; }
.tb-dl div { display: flex; align-items: center; gap: 9px; font-size: 11.5px; color: #0B1F55; }
.tb-dl i { width: 9px; height: 9px; border-radius: 50%; }
.tb-dl b { margin-left: auto; font-weight: 700; }
.tb-plot { position: relative; height: 150px; margin: 18px 4px 0 40px; border-bottom: 1px solid #D5E0EE; display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); }
.tb-gl { position: absolute; left: 0; right: 0; border-top: 1px dashed #E6EDF6; }
.tb-gl span { position: absolute; right: calc(100% + 8px); top: -7px; font-size: 9.5px; color: #4A5F86; white-space: nowrap; }
.tb-grp { position: relative; display: flex; align-items: flex-end; justify-content: center; gap: 4px; }
.tb-grp i { width: min(24px, 32%); border-radius: 5px 5px 0 0; }
.tb-xl { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); margin: 6px 4px 0 40px; text-align: center; font-size: 11px; color: #0B1F55; }
.st-key-bloc_affluence, .st-key-bloc_ctrl, .st-key-bloc_info { gap: 10px !important; background: #fff; border: 1px solid #EBF1F8; border-radius: 12px;
  box-shadow: 0 1px 2px rgba(16, 42, 90, .04), 0 6px 18px rgba(16, 42, 90, .04); }
.st-key-bloc_affluence { padding: 12px 16px 14px; }
.st-key-bloc_ctrl { padding: 8px 12px; }
.st-key-bloc_info { padding: 10px 16px; }
.tb-heat { display: grid; grid-template-columns: 34px repeat(19, minmax(0, 1fr)); gap: 3px; align-items: center; }
.tb-heat i { display: block; height: 16px; border-radius: 3px; }
.tb-heat span { font-size: 10px; color: #22396E; }
.tb-heat .hx { text-align: center; font-size: 9.5px; color: #4A5F86; white-space: nowrap; }
.tb-hl { display: flex; gap: 18px; flex-wrap: wrap; margin-top: 12px; font-size: 10.5px; color: #22396E; }
.tb-hl span { display: flex; align-items: center; gap: 7px; }
.tb-hl i { width: 9px; height: 9px; border-radius: 50%; }
.tb-pv-m { display: flex; justify-content: space-between; gap: 10px; margin-top: 10px; }
.tb-pv-m > div { display: flex; align-items: center; gap: 10px; padding: 6px 12px; border-radius: 9px; }
.tb-pv-m .b { background: #F7FAFE; border: 1px solid #E8EFF8; }
.tb-pv-m svg { width: 26px; height: 26px; }
.tb-pv-m small { display: block; font-size: 9.5px; color: #4A5F86; }
.tb-pv-m b { display: block; font-size: 14px; font-weight: 800; color: #0B1F55; }
.tb-pv-l { display: flex; gap: 18px; justify-content: center; margin: 10px 0 2px; font-size: 10px; color: #22396E; }
.tb-pv-l span { display: flex; align-items: center; gap: 7px; }
.tb-pv-l i { width: 18px; border-top: 2px solid #1B6EF3; }
.tb-pv-l i.p { border-top-style: dashed; }
.tb-svg { display: block; width: 100%; height: auto; }
.tb-note { display: flex; align-items: center; gap: 9px; margin-top: 8px; padding: 8px 11px; border-radius: 8px; background: #F4F8FD; font-size: 10px; color: #22396E; line-height: 1.45; }
.tb-note b, .tb-info b { flex: none; display: grid; place-items: center; width: 18px; height: 18px; border-radius: 50%; background: #1B6EF3; color: #fff; }
.tb-note svg { width: 12px; height: 12px; }
.tb-serp { display: grid; grid-template-columns: 96px repeat(5, minmax(0, 1fr)); column-gap: 8px; row-gap: 6px; align-items: center; margin-top: 14px; }
.tb-serp .noms { grid-column: 2 / -1; position: relative; height: 18px; margin: 0 6px; }
.tb-serp .noms.dense { height: 32px; }
.tb-serp .noms span { position: absolute; top: 0; transform: translateX(-50%); font-size: 10.5px; font-weight: 600; color: #0B1F55; white-space: nowrap; }
.tb-serp .noms span:first-child { transform: none; } .tb-serp .noms span:last-child { transform: translateX(-100%); }
.tb-serp .noms span.bas { top: 15px; }
.tb-serp .s { font-size: 10.5px; font-weight: 600; color: #22396E; white-space: nowrap; }
.tb-serp .c { position: relative; padding-top: 2px; }
.tb-serp .c i { display: block; height: 9px; border-radius: 5px; }
.tb-serp .c small { display: block; margin-top: 4px; font-size: 10px; color: #22396E; }
.tb-cg { display: flex; align-items: center; gap: 9px; }
.tb-cg .tb-barre { flex: none; width: 74px; }
.tb-cg b { font-weight: 600; }
.tb-circ { font-weight: 600; color: #7D142F; }
.tb-cgr { display: grid; grid-template-columns: 78px minmax(0, 1fr) 38px; gap: 12px; align-items: center; height: 31px; font-size: 11px; color: #0B1F55; }
.tb-cgr b { text-align: right; font-weight: 600; }
.tb-cgr .tb-barre { height: 8px; }
.tb-info { display: flex; align-items: center; gap: 14px; font-size: 11px; color: #22396E; line-height: 1.5; }
.tb-info b { width: 30px; height: 30px; }
.tb-info svg { width: 17px; height: 17px; }
:is(.st-key-aff_mode, .st-key-aff_periode, .st-key-vue_charge, .st-key-cmp_sens, .st-key-cmp_vue) [data-testid="stButtonGroup"] { gap: 4px; }
.st-key-aff_mode { display: flex; justify-content: flex-start; }
:is(.st-key-aff_mode, .st-key-aff_periode, .st-key-vue_charge, .st-key-cmp_sens, .st-key-cmp_vue) button { min-height: 28px !important; padding: 2px 14px !important; border: 0 !important; border-radius: 8px !important;
  background: #F4F8FD !important; color: #22396E !important; box-shadow: none !important; }
:is(.st-key-aff_mode, .st-key-aff_periode, .st-key-vue_charge, .st-key-cmp_sens, .st-key-cmp_vue) button p { font-size: 11.5px !important; font-weight: 600; }
.st-key-aff_mode [data-testid="stBaseButton-segmented_controlActive"] { background: #E1F6EC !important; color: #0A9A62 !important; }
:is(.st-key-vue_charge, .st-key-cmp_sens, .st-key-cmp_vue) [data-testid="stBaseButton-segmented_controlActive"] { background: #1B6EF3 !important; color: #fff !important; }

/* ── Page Comparaison des événements ── */
.tb-cmp-ks { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; }
.tb-cmp-k { padding: 12px 14px 13px; border-top-width: 4px !important; border-top-style: solid !important; }
.tb-cmp-k .n { font-size: 13.5px; font-weight: 800; color: #0B1F55; line-height: 1.3; }
.tb-cmp-k .d { margin-top: 2px; font-size: 11px; color: #4A5F86; }
.tb-cmp-k .v { margin: 8px 0 4px; font-size: 28px; font-weight: 800; color: #0B1F55; letter-spacing: -.02em; line-height: 1.1; }
.tb-cmp-k .v small { font-size: 11.5px; font-weight: 500; color: #4A5F86; letter-spacing: 0; }
.tb-cmp-k .l { margin-top: 2px; font-size: 11.5px; color: #22396E; }
.tb-cmp-b { margin-top: 12px; }
.tb-cmp-l i.tiret { width: 16px; height: 0; border-radius: 0; background: none !important; border-top: 2px dashed #9AA8C2; }
table.tb-cmp-t { width: 100%; margin-top: 8px; border-collapse: collapse; font-size: 12px; color: #0B1F55; }
.tb-cmp-t th { padding: 6px 8px; border-bottom: 1px solid #E3EBF5; text-align: left; font-size: 11px; font-weight: 600; color: #4A5F86; }
.tb-cmp-t td { padding: 9px 8px; border-bottom: 1px solid #EEF2F7; }
.tb-cmp-t .n { text-align: right; white-space: nowrap; }
.tb-cmp-p { display: inline-flex; align-items: center; gap: 7px; font-weight: 600; }
.tb-cmp-p i { flex: none; width: 10px; height: 10px; border-radius: 50%; }
.tb-lien { color: #1B4FB8; font-weight: 600; white-space: nowrap; cursor: pointer; }
.tb-lien:hover { text-decoration: underline; }
:is(.st-key-voir_carte, .st-key-ouvrir_tv) { display: flex; justify-content: flex-end; }
:is(.st-key-voir_carte, .st-key-ouvrir_tv) button { min-height: 32px !important; border: 1px solid #DCE6F2 !important; border-radius: 8px !important; background: #fff !important; color: #0B1F55 !important; }
:is(.st-key-voir_carte, .st-key-ouvrir_tv) button p { font-size: 11px !important; font-weight: 600; }
:is(.st-key-voir_carte, .st-key-ouvrir_tv) button:hover { border-color: #8AB6F7 !important; color: #0B63F3 !important; }
@media (max-width: 1200px) { .tb-g4 { grid-template-columns: repeat(2, minmax(0, 1fr)); } .tb-g2, .tb-g3 { grid-template-columns: minmax(0, 1fr); } }

/* ── Fréquentation : gare à l'instant t, prévision ── */
.tb-g4h { grid-template-columns: minmax(0, 1.7fr) repeat(3, minmax(0, 1fr)); }
.tb-g2e { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.tb-t5 { display: grid; grid-template-columns: 40px minmax(92px, 132px) minmax(0, 1fr) minmax(0, 1fr); gap: 18px; align-items: center; min-height: 36px;
  padding: 0 10px; border-bottom: 1px solid #EAF0F7; font-size: 11px; color: #0B1F55; }
.tb-t5:last-child { border-bottom: 0; }
.tb-t5 .nm { font-weight: 600; }
.tb-t5-h { min-height: 32px; margin-top: 12px; border: 0; border-radius: 8px; background: #F4F8FD; font-weight: 600; color: #0B2A73; }
.tb-t5-h em { font-style: normal; font-weight: 400; color: #4A5F86; }
.tb-t5-b { display: flex; align-items: center; gap: 10px; }
.tb-t5-b .tb-barre { flex: 1; height: 9px; }
.tb-t5-b b { flex: none; width: 46px; text-align: right; font-weight: 700; }
.tb-t5-b small { flex: none; width: 30px; font-size: 10px; color: #4A5F86; }
.tb-t5-g { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 28px; }
.tb-t5-col .tb-t5 { grid-template-columns: 34px minmax(80px, 128px) minmax(0, 1fr); gap: 14px; }
.tb-t5-h i { display: inline-block; width: 8px; height: 8px; margin-right: 6px; border-radius: 50%; }
@media (max-width: 900px) { .tb-t5-g { grid-template-columns: minmax(0, 1fr); } }
.tb-ctrl-t { font-size: 10.5px; color: #4A5F86; text-align: right; }
.tb-hero { display: flex; align-items: center; gap: 16px; padding: 14px 16px; border-radius: 12px; background: #7D142F; color: #fff;
  box-shadow: 0 8px 22px rgba(125, 20, 47, .22); }
.tb-hero img, .tb-hero .ph { flex: none; width: 96px; height: 76px; border-radius: 8px; object-fit: cover; }
.tb-hero .ph { display: grid; place-items: center; background: rgba(255, 255, 255, .12); }
.tb-hero .ph svg { width: 34px; height: 34px; color: #fff; }
.tb-hero > div { flex: 1; min-width: 0; }
.tb-hero-k { display: flex; align-items: center; gap: 8px; font-size: 10px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; color: #F5DCE3; }
.tb-hero-k i { width: 7px; height: 7px; border-radius: 50%; background: #12D483; box-shadow: 0 0 0 3px rgba(18, 212, 131, .25); }
.tb-hero-n { margin-top: 4px; font-size: 24px; font-weight: 800; letter-spacing: -.01em; line-height: 1.15; }
.tb-hero-l { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 14px; margin-top: 4px; font-size: 11px; line-height: 1.35; color: #FBEEF1; }
.tb-hero-l span { flex: none; white-space: nowrap; }
:is(.st-key-filtre_ligne, .st-key-charge_ligne, .st-key-charge_train, .st-key-zone, .st-key-zone_evt) [data-baseweb="select"] > div > div:first-child { flex: 1 1 auto; min-width: 0; }
:is(.st-key-filtre_ligne, .st-key-charge_ligne, .st-key-charge_train, .st-key-zone, .st-key-zone_evt) [data-baseweb="select"] > div > div:first-child > div { max-width: none !important; overflow: visible !important; text-overflow: clip !important; white-space: nowrap; }
.tb-hero-l b { font-size: 16px; font-weight: 800; color: #fff; }
.tb-hero-s { margin-top: 6px; font-size: 10.5px; color: #F5DCE3; }
/* Refonte gare la plus affluente : deux classements distincts */
.tb-hero-panel { min-width:0; height:100%; padding:15px; border-radius:14px; color:#fff; background:linear-gradient(145deg,#7D142F,#941B3C 58%,#681128); box-shadow:0 8px 22px rgba(125,20,47,.18); }
.tb-hero-title { display:flex; align-items:center; justify-content:space-between; gap:8px; margin-bottom:12px; }
.tb-hero-title b { display:block; font-size:13px; font-weight:800; letter-spacing:.04em; }
.tb-hero-title span { display:block; margin-top:3px; font-size:10px; color:#F5DCE3; }
.tb-hero-title i { font-size:9px; font-style:normal; color:#F5DCE3; letter-spacing:.08em; }
.tb-hero-cards { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:10px; }
.tb-hero-card { min-width:0; padding:10px; border-radius:11px; background:#fff; color:#0B1F55; box-shadow:0 3px 12px rgba(30,10,20,.12); }
.tb-hero-card-h { display:flex; justify-content:space-between; align-items:center; gap:5px; margin-bottom:8px; }
.tb-hero-pill { padding:4px 7px; border-radius:7px; font-size:9px; font-weight:800; color:#fff; white-space:nowrap; }
.tb-hero-pill.entree { background:#168C68; } .tb-hero-pill.sortie { background:#287BC1; }
.tb-hero-part { font-size:14px; font-weight:800; white-space:nowrap; }
.tb-hero-part small { font-size:8px; font-weight:600; color:#687894; }
.tb-hero-card img,.tb-hero-ph { display:block; width:100%; height:78px; border-radius:7px; object-fit:cover; background:#EEF3F8; }
.tb-hero-ph { display:grid; place-items:center; color:#7D142F; }
.tb-hero-ph svg { width:28px; height:28px; }
.tb-hero-name { margin-top:8px; font-size:18px; font-weight:800; color:#7D142F; }
.tb-hero-value { margin-top:1px; font-size:27px; font-weight:800; line-height:1.15; }
.tb-hero-value small { display:block; font-size:10px; font-weight:600; color:#536783; }
.tb-hero-foot { margin-top:8px; padding-top:7px; border-top:1px solid #E8EDF4; font-size:9px; color:#65758E; }
.tb-hero-note { margin-top:10px; font-size:9px; color:#F5DCE3; }
@media (max-width:700px) { .tb-hero-cards { grid-template-columns:1fr; } }
.tb-fc { padding: 14px 16px; border: 1.5px solid #BBD3FA; background: linear-gradient(180deg, #F3F8FF 0, #fff 110px); }
.tb-fc-h { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.tb-fc-h .tb-pv-l { margin: 0 0 0 auto; }
.tb-fc-tag { padding: 3px 10px; border-radius: 9px; background: #1B6EF3; color: #fff; font-size: 10px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; }
.tb-fc-b { display: grid; grid-template-columns: minmax(0, 1fr) 230px; gap: 18px; align-items: center; margin-top: 10px; }
.tb-fc-st { display: grid; gap: 9px; }
.tb-fc-st > div { padding: 9px 12px; border-radius: 9px; background: #fff; border: 1px solid #E3ECF7; }
.tb-fc-st small { display: block; font-size: 10px; color: #4A5F86; }
.tb-fc-st b { display: block; margin: 2px 0 1px; font-size: 18px; font-weight: 800; color: #0B1F55; }
.tb-fc-st b em { font-style: normal; font-size: 10.5px; font-weight: 500; color: #4A5F86; }
.tb-fc-st span { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; font-size: 10.5px; color: #22396E; }
.tb-fc-st .dv { display: inline-flex; align-items: center; gap: 3px; font-weight: 700; }
.tb-fc-st .dv svg { width: 11px; height: 11px; }
.tb-pv-l i.r { border-top-color: #0B1F55; }
.tb-pv-l i.z { width: 14px; height: 8px; border: 0; border-radius: 2px; background: rgba(27, 110, 243, .2); }
.tb-md { display: grid; grid-template-columns: 74px minmax(0, 1fr) minmax(0, 1fr); gap: 12px; align-items: center; min-height: 31px; font-size: 11px; color: #0B1F55; }
.tb-md-t { min-height: 0; margin: 8px 0 2px; font-size: 10px; font-weight: 600; color: #0B2A73; }
.tb-md-c { display: flex; align-items: center; gap: 8px; }
.tb-md-c .tb-barre { flex: 1; height: 8px; }
.tb-md-c b { flex: none; width: 40px; text-align: right; font-weight: 600; }
@media (max-width: 1200px) {
  .tb-g4h { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .tb-g4h > .tb-hero { grid-column: 1 / -1; }
  .tb-g2e, .tb-fc-b { grid-template-columns: minmax(0, 1fr); }
}

/* ── Fréquentation : cartes, événement, prévision ── */
.tb-kpi-2 { display: inline-flex; gap: 12px; }
.tb-kpi-2 > span { display: inline-flex; align-items: baseline; gap: 4px; }
.tb-kpi-2 small { font-size: 10.5px; font-weight: 500; color: #4A5F86; letter-spacing: 0; }
.tb-g2j { grid-template-columns: minmax(0, 1fr) minmax(0, 1.32fr); }
.tb-joj { padding: 12px 16px; }
.tb-joj-h { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.tb-joj-tag { padding: 3px 10px; border-radius: 9px; background: #7D142F; color: #fff; font-size: 10px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; white-space: nowrap; }
.tb-joj-d { margin-left: auto; font-size: 10.5px; color: #4A5F86; white-space: nowrap; }
.tb-joj-b { display: grid; grid-template-columns: 178px minmax(0, 1fr); gap: 14px; align-items: center; margin-top: 8px; }
.tb-joj-k small { display: block; font-size: 10px; color: #4A5F86; }
.tb-joj-k > b { display: block; margin: 3px 0 9px; font-size: 24px; font-weight: 800; line-height: 1.1; color: #7D142F; letter-spacing: -.01em; }
.tb-joj-k > b em { font-style: normal; font-size: 11px; font-weight: 500; color: #4A5F86; }
.tb-joj-c { display: grid; gap: 6px; }
.tb-joj-c > div { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 6px 10px; border-radius: 8px; background: #F4F8FD; font-size: 10.5px; color: #22396E; }
.tb-joj-c .dv { display: inline-flex; align-items: center; gap: 3px; font-size: 12.5px; font-weight: 800; white-space: nowrap; }
.tb-joj-c .dv svg { width: 11px; height: 11px; }
.tb-joj-k .ec { margin-top: 8px; }
.tb-joj-l { display: flex; flex-wrap: wrap; gap: 6px 16px; margin-top: 6px; font-size: 10px; color: #22396E; }
.tb-joj-l span { display: flex; align-items: center; gap: 6px; }
.tb-joj-l i { width: 16px; border-top: 3px solid; border-radius: 2px; }
.tb-joj-l em { font-style: normal; color: #4A5F86; }
.tb-fc-st .pic { padding: 12px 14px; border: 0; background: #7D142F; box-shadow: 0 10px 24px rgba(125, 20, 47, .3); }
.tb-fc-st .pic small { font-size: 11px; font-weight: 800; letter-spacing: .02em; color: #F5DCE3; }
.tb-fc-st .pic .dv { color: #fff !important; }
.tb-fc-st .pic b { font-size: 27px; color: #fff; }
.tb-fc-st .pic b em { color: #F5DCE3; }
.tb-fc-st .pic span { font-size: 12px; font-weight: 700; color: #fff; }
.tb-fc-tag.joj { background: #7D142F; }
.tb-pv-l b.pk { width: 10px; height: 10px; border-radius: 50%; background: #7D142F; }
.tb-heat i.ferme, .tb-hl i.ferme { background: repeating-linear-gradient(135deg, #E3E9F2 0 2px, #F7F9FC 2px 5px); }
.tb-hl i.ferme { border-radius: 2px; }
@media (max-width: 1200px) { .tb-g2j { grid-template-columns: minmax(0, 1fr); } }
@media (max-width: 760px) { .tb-joj-b { grid-template-columns: minmax(0, 1fr); } }

/* ── Gares les plus affluentes (dernier lot) ── */
.tb-aff { position: relative; overflow: hidden; display: flex; flex-direction: column; gap: 12px; padding: 16px; border-radius: 14px;
  color: #fff; background: radial-gradient(120% 90% at 100% 0%, #9B2347 0%, #7D142F 45%, #63102A 100%); box-shadow: 0 8px 22px rgba(125,20,47,.18); }
.tb-aff-deco { position: absolute; right: -18px; top: -26px; width: 210px; opacity: .13; filter: brightness(0) invert(1); pointer-events: none; }
.tb-aff-h { position: relative; display: flex; align-items: center; gap: 12px; }
.tb-aff-h .ic { flex: none; display: grid; place-items: center; width: 42px; height: 42px; border-radius: 11px; background: rgba(255,255,255,.14); }
.tb-aff-h .ic svg { width: 24px; height: 24px; }
.tb-aff-h b { display: block; font-size: 15px; font-weight: 800; letter-spacing: .02em; }
.tb-aff-h span { display: block; margin-top: 2px; font-size: 11px; color: #F5DCE3; }
.tb-aff-g { position: relative; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; flex: 1; }
.tb-aff-c { min-width: 0; display: flex; flex-direction: column; border-radius: 12px; background: #fff; color: #0B1F55; overflow: hidden;
  box-shadow: 0 4px 14px rgba(30,10,20,.16); }
.tb-aff-ch { display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 10px 10px 8px; }
.tb-aff-pill { display: inline-flex; align-items: center; gap: 6px; padding: 5px 10px 5px 8px; border-radius: 999px; font-size: 10.5px; font-weight: 800;
  color: #fff; white-space: nowrap; }
.tb-aff-pill svg { width: 14px; height: 14px; }
.tb-aff-pill.entree { background: #126F57; } .tb-aff-pill.sortie { background: #1F6FB8; }
.tb-tend { font-size: 13px; font-weight: 800; white-space: nowrap; }
.tb-tend.up { color: #12915F; } .tb-tend.down { color: #C0392B; } .tb-tend.eq, .tb-tend.nd { color: #5B6E93; }
.tb-aff-b { display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 6px 12px 10px; }
.tb-aff-n { display: flex; align-items: center; gap: 4px; min-width: 0; font-size: 17px; font-weight: 800; color: #7D142F; }
.tb-aff-n svg { flex: none; width: 16px; height: 16px; color: #0B1F55; }
.tb-aff-n span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tb-aff-v { display: flex; align-items: center; gap: 6px; margin-top: 2px; font-size: 30px; font-weight: 800; line-height: 1.05; letter-spacing: -.02em; }
.tb-aff-v small { font-size: 10px; font-weight: 600; line-height: 1.25; color: #4A5F86; letter-spacing: 0; }
.tb-aff-r { position: relative; flex: none; width: 74px; height: 74px; }
.tb-aff-r > span { position: absolute; inset: 0; display: grid; place-content: center; text-align: center; line-height: 1.05; }
.tb-aff-r b { font-size: 15px; font-weight: 800; color: #7D142F; }
.tb-aff-r small { display: block; font-size: 8px; color: #5B6E93; }
.tb-aff-f { display: flex; align-items: center; justify-content: center; gap: 6px; padding: 8px; border-top: 1px solid #EDF1F7; background: #F8FAFD;
  font-size: 11.5px; color: #22396E; }
.tb-aff-f svg { width: 15px; height: 15px; color: #7D142F; }
.tb-aff-s { flex: 1; display: flex; flex-direction: column; justify-content: space-around; gap: 6px; padding: 10px 12px; border-top: 1px solid #EDF1F7; }
.tb-aff-s > div { display: grid; grid-template-columns: 14px minmax(0, 104px) minmax(0, 1fr) 42px; gap: 8px; align-items: center; font-size: 12.5px; color: #22396E; }
.tb-aff-s .r { font-weight: 700; color: #7F93B3; } .tb-aff-s .nm { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tb-aff-s .tb-barre { height: 6px; } .tb-aff-s b { text-align: right; font-weight: 700; color: #0B1F55; }
.tb-aff-vide { display: grid; place-items: center; flex: 1; min-height: 160px; padding: 12px; font-size: 12px; color: #5B6E93; text-align: center; }
.tb-aff-note { position: relative; display: flex; align-items: center; gap: 7px; font-size: 10.5px; color: #F5DCE3; }
.tb-aff-note svg { flex: none; width: 16px; height: 16px; padding: 2px; border-radius: 50%; background: rgba(255,255,255,.18); color: #fff; }

/* ── Résumé de l’événement (page Fréquentation) ── */
.tb-jr { display: flex; flex-direction: column; gap: 12px; padding: 14px 16px; }
.tb-jr-h { display: flex; align-items: center; gap: 12px; }
.tb-jr-tag { flex: none; padding: 7px 14px; border-radius: 999px; background: #7D142F; color: #fff; font-size: 13px; font-weight: 800; letter-spacing: .02em; }
.tb-jr-h .sep { flex: none; width: 2px; height: 28px; background: #D5DEEA; }
.tb-jr-t { flex: 1; min-width: 0; font-size: 15px; font-weight: 800; color: #0B1F55; }
.tb-jr-t span { display: block; margin-top: 1px; font-size: 10.5px; font-weight: 500; color: #5B6E93; }
.tb-jr-emb { flex: none; height: 60px; width: auto; padding: 5px 8px; border-radius: 10px; background: #7D142F; } /* emblème en version négative : texte blanc */
.tb-jr-k { display: grid; grid-template-columns: 1.25fr 1fr 1fr; gap: 10px; }
.tb-jr-k .k { display: flex; align-items: center; gap: 10px; min-width: 0; padding: 10px 12px; border-radius: 11px; background: #F6F8FC; border: 1px solid #EBF0F7; }
.tb-jr-k .k.rose { background: #FBEFF2; border-color: #F5DCE3; }
.tb-jr-k .ic { flex: none; display: grid; place-items: center; width: 34px; height: 34px; color: #7D142F; }
.tb-jr-k .ic svg { width: 30px; height: 30px; }
.tb-jr-k .ic.rond { border-radius: 50%; background: #7D142F; color: #fff; } .tb-jr-k .ic.rond svg { width: 18px; height: 18px; }
.tb-jr-k b { display: block; font-size: 21px; font-weight: 800; color: #7D142F; line-height: 1.1; letter-spacing: -.01em; }
.tb-jr-k .lib { display: block; margin-top: 2px; font-size: 10.5px; line-height: 1.3; color: #22396E; }
.tb-jr-kv { display: flex; align-items: center; gap: 8px; } .tb-jr-kv i { width: 1.5px; height: 20px; background: #D9B6C1; }
.tb-jr-kv .tb-tend { font-size: 17px; }
.tb-jr-c { padding: 10px 12px 6px; border-radius: 11px; border: 1px solid #EBF0F7; }
.tb-jr-ct, .tb-jt { display: flex; align-items: center; gap: 8px; font-size: 13px; font-weight: 800; color: #0B1F55; }
.tb-jr-ct svg, .tb-jt svg { width: 18px; height: 18px; color: #7D142F; }
.tb-jt span { font-size: 11px; font-weight: 500; color: #5B6E93; }
.tb-jl { display: flex; flex-wrap: wrap; justify-content: center; gap: 6px 16px; margin-top: 4px; font-size: 10.5px; color: #22396E; }
.tb-jl i { display: inline-block; width: 8px; height: 8px; margin-right: 6px; border-radius: 50%; vertical-align: 0; }
.tb-jl em { font-style: normal; color: #5B6E93; }
.tb-jr-m { display: flex; align-items: center; gap: 10px; padding: 10px 14px; border-radius: 11px; font-size: 11.5px; color: #22396E; }
.tb-jr-m svg { flex: none; width: 22px; height: 22px; }
.tb-jr-m b { flex: none; font-size: 13px; } .tb-jr-m i { flex: none; width: 1.5px; height: 18px; background: currentColor; opacity: .3; }
.tb-jr-m span { flex: 1; font-style: italic; }
.tb-jr-m a { flex: none; font-weight: 700; color: #7D142F; text-decoration: none; white-space: nowrap; }
.tb-jr-m a:hover { text-decoration: underline; }
.tb-jr-m.vert { background: #EAF7F0; } .tb-jr-m.vert svg, .tb-jr-m.vert b { color: #12804F; }
.tb-jr-m.bleu { background: #EAF2FE; } .tb-jr-m.bleu svg, .tb-jr-m.bleu b { color: #1B5FD0; }
.tb-jr-m.rouge { background: #FBEDF0; } .tb-jr-m.rouge svg, .tb-jr-m.rouge b { color: #7D142F; }
.tb-jr-m.seul { background-color: #FBEFF2; } .tb-jr-m.seul svg, .tb-jr-m.seul b { color: #7D142F; }
.tb-jr-m.seul span { font-style: normal; }

/* ── Clic qui filtre la page : barre des filtres, éléments choisis ou estompés ── */
.tb-filtres { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; min-height: 30px; padding: 0 2px; font-size: 12px; color: #22396E; }
.tb-filtres .lib { font-weight: 700; color: #0B1F55; }
.tb-filtres.aide { flex-wrap: nowrap; gap: 8px; font-size: 11.5px; line-height: 1.35; color: #4A5F86; }
.tb-filtres.aide svg { flex: none; width: 18px; height: 18px; color: #7D142F; }
.tb-puce { display: inline-flex; align-items: center; gap: 6px; height: 28px; padding: 0 10px; border: 1px solid #E3A9B9; border-radius: 999px;
  background: #FBEFF2; color: #7D142F; font: 700 12px/1 'Plus Jakarta Sans', system-ui, sans-serif; cursor: pointer; }
.tb-puce:hover { background: #F6E5EA; }
.tb-puce svg { width: 12px; height: 12px; }
.tb-puce-tout { border: 0; background: none; padding: 0 4px; color: #1B5FD0; font: 600 12px/1 'Plus Jakarta Sans', system-ui, sans-serif;
  text-decoration: underline; cursor: pointer; }
.tb-cliq { cursor: pointer; border-radius: 8px; transition: background .1s, opacity .1s; }
.tb-cliq:hover { background: #F2F5FA; }
.tb-sel, .tb-sel:hover { background: #FBEFF2; box-shadow: inset 0 0 0 1px #E3A9B9; }
.tb-pale { opacity: .45; }
.tb-pale:hover { opacity: .8; }
.tb-svg .hv[data-clic] .zone { cursor: pointer; }
.tb-svg .hv[data-clic]:hover .zone { fill: rgba(11, 31, 85, .05); }
.tb-heat i[data-clic] { cursor: pointer; }
.tb-heat i[data-clic]:hover { box-shadow: inset 0 0 0 2px #0B1F55; }
.tb-heat .hx.sel, .tb-heat .hx.sel span { color: #7D142F; font-weight: 800; }
.tb-heat i.pale { opacity: .35; }
.tb-jg.tb-cliq, .tb-t5.tb-cliq, .tb-fh-r.tb-cliq { margin: 0 -6px; padding-left: 6px; padding-right: 6px; }
.tb-t5.tb-cliq { margin: 0; padding: 0 10px; }
.tb-jg .site { display: inline-block; margin-left: 6px; padding: 1px 6px; border-radius: 6px; background: #F6E5EA; color: #7D142F;
  font-size: 9.5px; font-weight: 700; font-style: normal; vertical-align: 1px; }
.tb-aff-b.tb-cliq { margin: 0 6px 4px; padding: 6px 6px 8px; }
.tb-aff-s > div.tb-cliq { margin: 0 -6px; padding: 2px 6px; }
.tb-grp.tb-cliq { border-radius: 6px 6px 0 0; }
.tb-xl span.tb-cliq { border-radius: 6px; }
.tb-jr-m a[data-clic] { cursor: pointer; }
.tb-serp .c[data-clic] { cursor: pointer; border-radius: 6px; padding: 2px 3px 0; margin: 0 -3px; }
.tb-serp .c[data-clic]:hover { background: #F2F5FA; }
.tb-serp .c.sel { background: #FBEFF2; box-shadow: inset 0 0 0 1.5px #7D142F; }
.tb-serp .c.pale { opacity: .32; }
.tb-serp .noms span[data-clic] { cursor: pointer; border-radius: 4px; padding: 0 2px; }
.tb-serp .noms span[data-clic]:hover { background: #F2F5FA; }
.tb-serp .noms span.sel { color: #7D142F; font-weight: 800; }
.tb-tab tr[data-clic] { cursor: pointer; }
.tb-tab tr[data-clic]:hover td { background: #F2F5FA; }
.tb-tab tr.sel td { background: #FBEFF2; }
.tb-tab tr.sel td:first-child { box-shadow: inset 3px 0 0 #7D142F; }
.tb-md.tb-cliq { margin: 0 -6px; padding: 0 6px; }
.tb-kpi-v .vfs { font-size: 16px; line-height: 1.25; }
.tb-ptitle small { display: block; margin-top: 1px; font-size: 10.5px; font-weight: 700; color: #7D142F; white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis; }
.tb-stop[data-clic] { cursor: pointer; border-radius: 8px; }
.tb-stop[data-clic]:hover .nm { color: #1B5FD0; }
.tb-stop.choisie .nm { color: #7D142F; font-weight: 800; }
.tb-stop.choisie .pt i { border-color: #7D142F; box-shadow: 0 0 0 4px rgba(125, 20, 47, .25); }
.tb-stop.choisie .pt b { box-shadow: 0 0 0 4px rgba(125, 20, 47, .35); }

/* ── Infobulles des graphiques (CSS pur, sans JavaScript) ── */
.tb-svg .hv .zone { fill: transparent; cursor: crosshair; }
/* Infobulle des graphiques en HTML (barres, cases de la carte de chaleur, tronçons) : attribut data-tip */
[data-tip] { position: relative; }
[data-tip]:hover::after { content: attr(data-tip); position: absolute; z-index: 60; left: 50%; bottom: calc(100% + 6px); transform: translateX(-50%);
  padding: 5px 9px; border-radius: 7px; background: #0B1F55; color: #fff; font: 600 11.5px/1.3 'Plus Jakarta Sans', sans-serif;
  white-space: nowrap; pointer-events: none; box-shadow: 0 6px 16px rgba(11,31,85,.25); }
[data-tip]:hover { filter: brightness(1.08); }
.tb-barre[data-tip] { overflow: visible; } .tb-barre[data-tip] > span { border-radius: inherit; }
.tb-spark .hv .zone { fill: transparent; } .tb-spark .hv .tip, .tb-spark .hv .gd { opacity: 0; pointer-events: none; }
.tb-spark .hv:hover .tip, .tb-spark .hv:hover .gd { opacity: 1; } .tb-spark { overflow: visible; }
.tb-svg .hv .tip, .tb-svg .hv .gd { opacity: 0; pointer-events: none; transition: opacity .08s; }
.tb-svg .hv:hover .tip, .tb-svg .hv:hover .gd { opacity: 1; }
.tb-svg .hv .tip text { font-size: 11px; }

/* ── Page de l’événement ── */
.tb-je-g { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; margin-top: 10px; }
.tb-je { display: flex; flex-direction: column; gap: 2px; min-width: 0; padding: 10px 12px; border-radius: 10px; }
.tb-je small, .tb-jp small { font-size: 11px; font-weight: 700; color: #0B1F55; }
.tb-je b { font-size: 26px; font-weight: 800; letter-spacing: -.01em; line-height: 1.15; }
.tb-je span, .tb-jp span { font-size: 10.5px; color: #4A5F86; }
.tb-spark { display: block; width: 100%; height: 38px; margin-top: 4px; }
.tb-jp { display: flex; flex-direction: column; gap: 4px; min-width: 0; padding: 10px 12px; border-radius: 10px; background: #F6F8FC; }
.tb-jp b { font-size: 21px; font-weight: 800; color: #0B1F55; }
.tb-jp .tb-barre { height: 7px; margin-top: 4px; }
.tb-jg { display: grid; grid-template-columns: 18px minmax(0, 1fr) auto; grid-template-areas: "r nm p" ". br br" ". sm sm"; column-gap: 8px;
  padding: 7px 0; border-bottom: 1px solid #EEF2F8; font-size: 12px; color: #0B1F55; }
.tb-jg:last-child { border-bottom: 0; }
.tb-jg .r { grid-area: r; font-weight: 700; } .tb-jg .nm { grid-area: nm; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tb-jg b { grid-area: p; font-weight: 800; } .tb-jg b.up { color: #12915F; } .tb-jg b.down { color: #7D142F; }
.tb-jg .tb-barre { grid-area: br; height: 6px; margin-top: 4px; } .tb-jg small { grid-area: sm; margin-top: 2px; font-size: 10px; color: #5B6E93; }
.tb-jn { margin-top: 8px; font-size: 10.5px; line-height: 1.5; color: #5B6E93; }
@media (max-width: 900px) { .tb-jr-k, .tb-aff-g { grid-template-columns: minmax(0, 1fr); } .tb-jr-m { flex-wrap: wrap; } }

/* ── Fréquentation : données réelles (erreurs, nombreuses gares, absence de prévision) ── */
.tb-err { padding: 16px 18px; border: 1.5px solid #F2C4CF; background: #FFF7F9; }
.tb-err-h { display: flex; align-items: center; gap: 10px; font-size: 15px; font-weight: 800; color: #7D142F; }
.tb-err-h b { flex: none; display: grid; place-items: center; width: 24px; height: 24px; border-radius: 50%; background: #7D142F; color: #fff; font-size: 14px; }
.tb-err-t { margin-top: 10px; font-size: 12.5px; font-weight: 700; color: #0B1F55; }
.tb-err pre { margin: 8px 0 0; padding: 10px 12px; border-radius: 8px; background: #fff; border: 1px solid #F0D9DF;
  font: 11px/1.5 ui-monospace, Consolas, monospace; color: #4A1424; white-space: pre-wrap; word-break: break-word; }
.tb-err-c { margin-top: 10px; font-size: 11.5px; line-height: 1.55; color: #22396E; }
.tb-sim { display: flex; align-items: center; gap: 9px; padding: 8px 12px; border-radius: 9px; background: #FFF4E5; border: 1px solid #F8D9A8;
  font-size: 11.5px; color: #7A4A00; }
.tb-sim b { flex: none; display: grid; place-items: center; width: 18px; height: 18px; border-radius: 50%; background: #C2570C; color: #fff; font-size: 11px; }
.tb-t5 .nm { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tb-fh { display: grid; gap: 2px; margin-top: 12px; }
.tb-fh-r { display: grid; grid-template-columns: minmax(84px, 128px) minmax(0, 1fr) minmax(0, 1fr); gap: 14px; align-items: center;
  min-height: 25px; font-size: 11px; color: #0B1F55; }
.tb-fh-r .nm { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 600; }
.tb-fh-r > div { display: flex; align-items: center; gap: 8px; }
.tb-fh-r .tb-barre { flex: 1; height: 8px; }
.tb-fh-r b { flex: none; width: 46px; text-align: right; font-weight: 700; }
.tb-fh-h { min-height: 24px; border-radius: 8px; padding: 0 0 0 2px; background: #F4F8FD; font-size: 10px; font-weight: 600; color: #0B2A73; }
.tb-fc-vide { padding: 14px; border-radius: 9px; background: #fff; border: 1px dashed #A9C5F2; font-size: 11.5px; line-height: 1.5; color: #22396E; }
.tb-vide-b { padding: 26px 8px; text-align: center; font-size: 11.5px; line-height: 1.5; color: #4A5F86; }

/* ── Adaptatif ── */
@media (max-width: 1320px) { .tb-live { margin-left: 40px; } }
@media (max-width: 1200px) {
  .tb-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  [data-testid="stHorizontalBlock"]:has(.st-key-panneau) { flex-wrap: wrap !important; }
  [data-testid="stHorizontalBlock"]:has(.st-key-panneau) > [data-testid="stColumn"],
  [data-testid="stHorizontalBlock"]:has(.st-key-panneau) > [data-testid="column"] {
    flex: 1 1 100% !important; width: 100% !important; min-width: 100% !important; }
  .st-key-panneau [data-testid="stHorizontalBlock"] { flex-wrap: nowrap !important; }
  .st-key-panneau [data-testid="stHorizontalBlock"] > [data-testid="stColumn"],
  .st-key-panneau [data-testid="stHorizontalBlock"] > [data-testid="column"] { min-width: 0 !important; width: auto !important; flex: 1 1 0 !important; }
}
@media (max-width: 1120px) { .tb-banniere { display: none; } }
@media (max-width: 900px) { .tb-live { display: none; } }
@media (max-width: 760px) {
  .tb-sidebar { display: none; }
  .block-container, [data-testid="stMainBlockContainer"] { padding-left: 16px !important; }
  .tb-header { margin-left: -16px; }
}
"""


def _h(s: str) -> str:
    """HTML compacté sur une ligne (évite l'interprétation Markdown)."""
    return re.sub(r"\n\s*", "", s.strip())


def md(html: str, conteneur=st):
    conteneur.markdown(_h(html), unsafe_allow_html=True)


# ── Clic qui filtre la page ──
# Un bloc « cliquable » est affiché par un petit composant (dossier composant_clic/) : il montre le même HTML
# que md(), et renvoie la valeur de l'élément cliqué (attribut data-clic="…"), par exemple « gare:Pikine »,
# « heure:8 », « jour:2026-11-04 », « train:T3 ». Le clic relance la page, qui lit cette valeur au début
# (fonction clics) et filtre tous ses blocs. L'écran TV n'a pas de clic.
_COMPOSANT_CLIC = components.declare_component("bloc_cliquable", path=str(Path(__file__).parent / "composant_clic"))


def relancer():
    """Réaffiche la page : seulement le fragment en cours si possible, sinon toute l'application."""
    try:
        st.rerun(scope="fragment")
    except StreamlitAPIException:
        st.rerun()


def bloc(html: str, cle: str, conteneur=None, doc: str = "", hauteur: int = 0) -> None:
    """Affiche un bloc HTML cliquable. cle = « clic_<page>_<bloc> » ; doc = page complète (carte) affichée
    dans un cadre de hauteur fixe."""
    if conteneur is not None:
        with conteneur:
            return bloc(html, cle, None, doc, hauteur)
    v = _COMPOSANT_CLIC(html=_h(html) if html else "", doc=doc, hauteur=hauteur, key=cle, default=None)
    # Clic arrivé pendant cette exécution (rare) : la page est relancée une fois pour le prendre en compte
    n = v.get("n") if isinstance(v, dict) else None
    if n and n != ss.get("_n_" + cle) and n != ss.get("_relance_" + cle):
        ss["_relance_" + cle] = n
        relancer()


def clics(page: str) -> list[str]:
    """Valeurs cliquées sur les blocs de la page depuis l'exécution précédente ; chacune n'est traitée qu'une fois."""
    out = []
    for k in [k for k in list(ss.keys()) if isinstance(k, str) and k.startswith(f"clic_{page}_")]:
        v = ss.get(k)
        if isinstance(v, dict) and v.get("n") and v["n"] != ss.get("_n_" + k):
            ss["_n_" + k] = v["n"]
            out.append(str(v.get("cle", "")))
    return out


def html_filtres(puces: list[tuple[str, str]], aide: str) -> str:
    """Barre « Filtres actifs » : une puce par filtre (un clic la retire) et « Tout effacer ».
    Sans filtre : une ligne qui dit quoi cliquer. puces = [(texte, valeur renvoyée au clic), …]"""
    if not puces:
        return f'<div class="tb-filtres aide">{ICO["main"]}<span>{aide}</span></div>'
    return ('<div class="tb-filtres"><span class="lib">Filtres actifs :</span>'
            + "".join(f'<button type="button" class="tb-puce" data-clic="{esc(v)}" aria-label="Retirer le filtre {esc(t)}">'
                      f'{esc(t)}{ICO["croix"]}</button>' for t, v in puces)
            + '<button type="button" class="tb-puce-tout" data-clic="effacer">Tout effacer</button></div>')


@st.cache_data(show_spinner=False)
def _img(nom: str) -> str:
    try:
        return base64.b64encode((ASSETS / nom).read_bytes()).decode()
    except OSError:
        return ""


def _img_tag(nom: str, cls: str = "", largeur: int | None = None) -> str:
    b64 = _img(nom)
    if not b64:
        return ""
    w = f' width="{largeur}"' if largeur else ""
    return f'<img class="{cls}" src="data:image/png;base64,{b64}"{w} alt="">'


def date_fr(d: datetime) -> str:
    return f"{JOURS[d.weekday()]} {d.day} {MOIS[d.month - 1]} {d.year}"


ETAT_DEMO = ("Données de démonstration", "#1B6EF3")
ETAT_SIMULE = ("Données simulées", "#C2570C")


def html_entete(maj: datetime, titre: str = "Suivi des trains",
                sous_titre: str = "Horaires théoriques GTFS · positions simulées",
                etat: tuple[str, str] | None = None, evt: "Evenement | None" = None) -> str:
    """En-tête de page. « etat » = (libellé, couleur) de l'indicateur de fraîcheur des données ; evt : événement de la
    page (sa bannière), sinon celui mis en avant."""
    libelle, coul = etat or (ETAT_SIMULE if REEL else ETAT_DEMO)
    return f"""
<div class="tb-header">
  <div><div class="tb-h1">{titre}</div><div class="tb-sous">{sous_titre}</div></div>
  <div class="tb-live">
    <div class="tb-live-l"><i style="background:{coul};box-shadow:0 0 0 3px {coul}29"></i>{libelle}</div>
    <div class="tb-live-d"><span>{date_fr(maj)}</span><span>•</span>{ICO["horloge"]}<span>{maj:%H:%M}</span></div>
  </div>
  {banniere("tb-banniere", evt)}
</div>"""


def banniere(cls: str, evt: "Evenement | None" = None) -> str:
    """Bannière de l'en-tête : celle de l'événement de la page ou mis en avant, sinon la bannière habituelle (celle
    envoyée dans la page d'admin s'il y en a une, sinon celle du projet)."""
    e = evt or evenement_actif()
    if e and e.image:
        return f'<img class="{cls}" src="{e.image}" alt="{esc(e.libelle)}">'
    src = _image_fichier(PARAM.banniere) if PARAM.banniere else ""
    return f'<img class="{cls}" src="{src}" alt="">' if src else _img_tag("banniere_defaut.png", cls)


def html_logo(fond: str, cls: str = "", largeur: int | None = None) -> str:
    """Logo à fond transparent. « clair » : en couleurs, pour les fonds clairs (écran TV). « rouge » : pour le bordeaux
    (barre latérale) : le logo intact sur une carte blanche (par défaut), ou sa version blanche si la page d'admin le
    demande (Réglages du tableau de bord). Celui envoyé dans la page d'admin s'il y en a un, sinon celui du projet."""
    if fond == "rouge" and PARAM.logo_fond_rouge != "blanc":
        return f'<div class="tb-logo-carte">{html_logo("clair")}</div>'
    nom = PARAM.logo_rouge if fond == "rouge" else PARAM.logo_clair
    src = _image_fichier(nom, 400) if nom else ""
    if src:
        w = f' width="{largeur}"' if largeur else ""
        return f'<img class="{cls}" src="{src}"{w} alt="Logo">'
    return _img_tag("logo_senter_blanc.png" if fond == "rouge" else "logo_senter.png", cls, largeur)


def html_bandeau_gtfs(d: dict) -> str:
    """Rappel de la nature des positions (et des arrêts GTFS non reconnus, s'il y en a)."""
    if not REEL:
        return html_bandeau_simule()
    txt = ("Horaires théoriques du GTFS : la position de chaque train est calculée à l'instant présent "
           "(arrêts en gare compris). Les retards sont simulés : aucune donnée GPS ni GTFS-RT n'est connectée.")
    if d.get("non_associes"):
        txt += (" Arrêts GTFS non reconnus dans Ref_Gares (ignorés) : " + ", ".join(d["non_associes"][:6])
                + ("…" if len(d["non_associes"]) > 6 else "") + ".")
    return f'<div class="tb-sim"><b>i</b><span>{esc(txt)}</span></div>'


def html_bandeau_simule() -> str:
    """Bandeau des pages sans vraie source, quand l'application tourne en mode réel."""
    if not REEL:
        return ""
    return ('<div class="tb-sim"><b>!</b><span>Page de démonstration : chiffres simulés, en attente d\'une source réelle '
            '(positions des trains). Seule la page <strong>Fréquentation</strong> lit les vraies données.</span></div>')


def _delta(v: int, suffixe: str = "", moins_est_mieux: bool = False) -> str:
    if v == 0:
        return f'<span class="dv" style="color:#4A5F86">= 0{suffixe}</span>'
    bon = v < 0 if moins_est_mieux else v > 0
    return (f'<span class="dv" style="color:{"#0FA96D" if bon else ROUGE}">'
            f'{ICO["haut" if v > 0 else "bas"]}<span>{v:+d}{suffixe}</span></span>')


def carte_kpi(ic, fond, coul, label, valeur, bas) -> str:
    return (f'<div class="tb-card tb-kpi"><div class="tb-kpi-ic" style="background:{fond};color:{coul}">{ICO[ic]}</div>'
            f'<div class="tb-kpi-t"><div class="tb-kpi-l">{label}</div><div class="tb-kpi-v">{valeur}</div>'
            f'<div class="tb-kpi-d">{bas}</div></div></div>')


def dec(x: float) -> str:
    s = f"{x:.1f}".replace(".", ",")
    return s[:-2] if s.endswith(",0") else s


def html_kpis(d: dict) -> str:
    trains = d["trains"]
    n = len(trains)
    ok = sum(t["ecart"] < SEUIL_RETARD for t in trains)
    retards = [t["ecart"] for t in trains if t["ecart"] >= SEUIL_RETARD]
    dep, tid = prochain_depart(d)
    moyen = dec(sum(retards) / len(retards)) if retards else "0"
    return '<div class="tb-kpis">' + "".join([
        carte_kpi("train", "#D9F5EA", "#12B97A", "Trains en circulation", f"{n} / {PARC_RAMES}",
                  f'<span class="sm">{PARC_RAMES - n} rame(s) en réserve</span>' if n <= PARC_RAMES else
                  f'<span class="sm">selon le GTFS · plus que le parc déclaré ({PARC_RAMES})</span>'),
        carte_kpi("reveil", "#E3F0FE", "#0A6CF5", "Ponctualité", f"{round(ok / n * 100)} %" if n else "—",
                  f'<span class="sm">{ok} sur {n} à l\'heure (retard &lt; {SEUIL_RETARD} min)</span>'),
        carte_kpi("sirene", "#F6E5EA", ROUGE, "Retard moyen", f"{moyen} min",
                  f'<span class="sm">sur {len(retards)} train(s) en retard</span>'),
        carte_kpi("depart", "#E3F0FE", "#0A66F0", "Prochain départ <em>(Dakar)</em>", f"{dep:%H:%M}",
                  f'<span class="sm">{tid} · Dakar → AIBD</span>'),
    ]) + "</div>"


def html_kpis_gare(d: dict, g: str, montees: float | None) -> str:
    """Suivi des trains, filtre « Gare » : trains attendus, prochain passage, retard des trains attendus, montées."""
    gi = NOMS.index(g)
    att = sorted(((m, t) for t in d["trains"] if (m := passage_gare(t, gi)) is not None), key=lambda x: x[0])
    proches = [(m, t) for m, t in att if m <= 30]
    retards = [t["ecart"] for _, t in proches]
    m0, t0 = att[0] if att else (None, None)
    return '<div class="tb-kpis">' + "".join([
        carte_kpi("train", "#D9F5EA", "#12B97A", "Trains attendus <em>(30 min)</em>", f"{len(proches)}",
                  f'<span class="sm">à {esc(g)}, dans les deux sens</span>'),
        carte_kpi("depart", "#E3F0FE", "#0A6CF5", "Prochain passage",
                  (f"{(d['maj'] + timedelta(minutes=m0)):%H:%M}" if m0 is not None and m0 >= .5 else ("À quai" if m0 is not None else "—")),
                  f'<span class="sm">{esc(t0["id"])} · {ligne(t0)} · {dans_txt(m0)}</span>' if t0 else '<span class="sm">aucun train en ligne vers cette gare</span>'),
        carte_kpi("sirene", "#F6E5EA", ROUGE, "Retard moyen <em>(attendus)</em>",
                  f"{dec(sum(retards) / len(retards))} min" if retards else "—",
                  f'<span class="sm">{sum(r >= SEUIL_RETARD for r in retards)} en retard sur {len(retards)}</span>' if retards
                  else '<span class="sm">aucun train dans les 30 minutes</span>'),
        carte_kpi("groupe", "#E3F0FE", "#0A66F0", "Montées <em>(1 h)</em>", nb(montees) if montees is not None else "—",
                  f'<span class="sm">validations en entrée à {esc(g)}</span>' if montees is not None
                  else '<span class="sm">validations indisponibles</span>'),
    ]) + "</div>"


def html_ligne(t: dict, gare_sel: str | None = None) -> str:
    """Ligne Dakar – AIBD du train suivi ; chaque gare est cliquable (filtre « Gare » de la page Suivi)."""
    etats = etats_troncons(t)
    n = len(etats)
    degrade = ",".join(f"{TRONCON_LIGNE[e]} {i / n * 100:.2f}% {(i + 1) / n * 100:.2f}%" for i, e in enumerate(etats))
    arrets = []
    for i, (nom, km) in enumerate(GARES):
        term = i in (0, len(GARES) - 1)
        cls = (f'tb-stop {etat_gare(i, t)}{" term" if term else ""}{" heure" if t["ecart"] < SEUIL_RETARD else ""}'
               f'{" decale" if len(GARES) > 8 and i % 2 else ""}{" choisie" if nom == gare_sel else ""}')
        pt = f'<b>{ICO["avion" if i else "train"]}</b>' if term else "<i></i>"
        aide = "Retirer le filtre" if nom == gare_sel else f"Voir les trains attendus à {nom}"
        arrets.append(f'<div class="{cls}" data-clic="gare:{esc(nom)}" aria-label="{esc(aide)}"><div class="pt">{pt}</div>'
                      f'<div class="nm">{esc(nom)}</div><div class="km">{dec(km)} km</div></div>')
    return f"""
<div class="tb-card tb-ligne">
  <div class="tb-ligne-h"><div class="tb-ct">Ligne Dakar – AIBD <span>(cliquez sur une gare)</span></div><small>Train suivi : <b>{esc(t["id"])}</b> · {ligne(t)}</small></div>
  <div class="tb-rail{" dense" if len(GARES) > 8 else ""}"><div class="tb-rail-bar" style="background:linear-gradient(90deg,{degrade})"></div>{"".join(arrets)}</div>
</div>"""


def html_tableau(trains: list[dict], train_sel: str | None = None, gare_sel: str | None = None,
                 passages: dict | None = None) -> str:
    """Détail des trains : une ligne cliquable par train (« Suivre ») ; avec une gare choisie, les trains attendus
    à cette gare, par ordre d'arrivée, et l'heure de passage estimée."""
    lignes = []
    for t in trains:
        s, c = statut(t)
        quand = esc(t["prochain"])
        if passages and t["id"] in passages:
            m = passages[t["id"]]
            quand = f'{dans_txt(m)} <small>({(maintenant() + timedelta(minutes=m)):%H:%M})</small>' if m >= .5 else dans_txt(m)
        sel = ' class="sel"' if t["id"] == train_sel else ""
        lignes.append(
            f'<tr data-clic="train:{esc(t["id"])}" aria-label="Suivre le train {esc(t["id"])}"{sel}>'
            f'<td><span class="tb-tag" style="background:{t["couleur"]}">{esc(t["id"])}</span></td>'
            f'<td class="lg">{ligne(t)}</td><td>{esc(t["position"])}</td><td>{quand}</td>'
            f'<td><span class="tb-ec {c}">{ecart_txt(t)}</span></td>'
            f'<td><span class="tb-st {c}">{ICO["train"]}{s}</span></td><td>{t["vitesse"]} km/h</td></tr>')
    if not trains:
        lignes.append(f'<tr><td colspan="7" style="text-align:center;color:#5B6E93">Aucun train attendu à {esc(gare_sel or "")}.</td></tr>')
    cols = "".join(f'<col style="width:{w}%">' for w in (8.8, 14.7, 18.1, 16.6, 14.9, 15.8, 11.1))
    titre = (f"Prochains passages à {esc(gare_sel)} <span>(trains en ligne, dans les deux sens · cliquez sur un train pour le suivre)</span>"
             if gare_sel else "Détail des trains <span>(positions simulées depuis le GTFS · cliquez sur un train pour le suivre)</span>")
    return f"""
<div class="tb-tab-t">
  <div class="tb-ct">{titre}</div>
  <table class="tb-tab"><colgroup>{cols}</colgroup>
    <thead><tr><th>N° train</th><th>Ligne</th><th>Position actuelle</th><th>{"Passage à " + esc(gare_sel) if gare_sel else "Prochain arrêt"}</th><th>Écart</th><th>Statut</th><th>Vitesse</th></tr></thead>
    <tbody>{"".join(lignes)}</tbody>
  </table>
</div>"""


def html_carte_train(t: dict, selection: bool) -> str:
    s, c = statut(t)
    n = len(GARES) - 1
    p = pk_vers_idx(t["pk"]) / n
    q = NOMS.index(t["prochain"])
    if t["sens"] > 0:
        dernier = max(q - 1, 0) / n
        vert, bleu, origine = (0, dernier), (dernier, max(p, dernier)), 0
        passe = lambda i: i / n <= dernier
    else:
        dernier = min(q + 1, n) / n
        vert, bleu, origine = (dernier, 1), (min(p, dernier), dernier), n
        passe = lambda i: i / n >= dernier
    barres = "".join(f'<span class="f" style="left:{a * 100:.2f}%;width:{(b - a) * 100:.2f}%;background:{coul}"></span>'
                     for (a, b), coul in ((vert, VERT), (bleu, BLEU)) if b > a)
    points = "".join(f'<span class="d{" o" if i == origine else " fait" if passe(i) else ""}" style="left:{i / n * 100:.2f}%"></span>'
                     for i in range(n + 1))
    return f"""
<div class="tb-tc{" sel" if selection else ""}">
  <div class="tb-tc-h">
    <span class="tb-tc-b" style="background:{t["couleur"]}">{t["id"]}</span>
    <span class="tb-tc-r">{ligne(t).replace("→", "&nbsp;→&nbsp;")}</span>
    <span class="tb-pill {c}">{s}</span>
    <span class="tb-tc-c">{ICO["chevron"]}</span>
  </div>
  <div class="tb-mini"><span class="ln"></span>{barres}{points}<span class="m" style="left:{p * 100:.2f}%"></span></div>
  <div class="tb-tc-f"><span class="lab">Position</span><span>{t["position"]}</span><i>|</i><span class="{c}">{ecart_txt(t)}</span><i>|</i><span>{t["vitesse"]} km/h</span></div>
</div>"""


CARTE_HTML = r"""<!doctype html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="__LEAFLET__/leaflet.css">
<script src="__LEAFLET__/leaflet.js"></script>
<style>
__POLICE__
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:transparent;font-family:'Plus Jakarta Sans',system-ui,sans-serif;color:#0B1F55}
.card{position:absolute;inset:0;background:#fff;border:1px solid #EBF1F8;border-radius:12px;overflow:hidden}
.head{position:absolute;left:14px;top:0;height:36px;display:flex;align-items:center;font-size:14px;font-weight:700;letter-spacing:-.005em}
#map{position:absolute;left:4px;right:4px;top:35px;bottom:4px;border-radius:9px;background:#CFE6F7}
.legend{position:absolute;top:17px;right:6px;z-index:1000;display:flex;align-items:center;gap:17px;height:40px;padding:0 15px;background:#fff;border-radius:9px;box-shadow:0 4px 16px rgba(16,42,90,.12);font-size:9.5px;font-weight:500;white-space:nowrap}
.legend span{display:flex;align-items:center;gap:7px}
.legend i{width:8px;height:8px;border-radius:50%}
.ctl{position:absolute;right:16px;z-index:1000;background:#fff;border-radius:8px;box-shadow:0 2px 10px rgba(16,42,90,.16)}
.compass{top:68px;width:34px;height:40px;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:1px;cursor:pointer;font-size:9px;font-weight:800}
.compass svg{width:12px;height:12px;fill:#0B2A73}
.zoom{top:142px;width:34px;display:flex;flex-direction:column}
.zoom button{all:unset;display:grid;place-items:center;width:34px;height:36px;cursor:pointer;color:#0B3D91;font:400 20px/1 'Plus Jakarta Sans',system-ui,sans-serif}
.zoom button+button{border-top:1px solid #E6EDF6}
.zoom button:hover,.compass:hover{background:#F3F7FD}
.leaflet-container{font-family:inherit;background:#CFE6F7}
.leaflet-tooltip.lbl{background:none;border:0;box-shadow:none;padding:0;font-size:12.5px;font-weight:700;color:#0B1F55;text-shadow:0 0 2px #fff,0 0 4px #fff,0 0 7px #fff}
.leaflet-tooltip.lbl.t{font-size:13.5px;font-weight:800}
.leaflet-tooltip.lbl:before{display:none}
.leaflet-tooltip.tip{font-family:inherit;font-size:11px;line-height:1.45;color:#0B1F55;border:0;border-radius:8px;padding:6px 9px;box-shadow:0 6px 18px rgba(16,42,90,.2)}
.gare{width:13px;height:13px;border-radius:50%;background:#fff;border:3px solid #0D3A86;box-shadow:0 1px 3px rgba(0,0,0,.25)}
.tr{width:100%;height:100%;border-radius:50%;border:2px solid #fff;display:grid;place-items:center;box-shadow:0 2px 6px rgba(9,30,66,.35)}
.tr svg{width:56%;height:56%;fill:#fff}
.tr.sel{animation:pulse 1.8s ease-out infinite}
.tr.theo{background:#1B82FD;opacity:.92}
.num{position:absolute;left:50%;transform:translateX(-50%);padding:1px 6px;border-radius:6px;background:#fff;font-size:10.5px;font-weight:800;line-height:15px;white-space:nowrap;box-shadow:0 1px 4px rgba(9,30,66,.25);pointer-events:none}
.num.n{bottom:calc(100% + 3px)}
.num.s{top:calc(100% + 3px)}
@keyframes pulse{0%{box-shadow:0 0 0 0 color-mix(in srgb,var(--c) 55%,transparent),0 2px 6px rgba(9,30,66,.35)}100%{box-shadow:0 0 0 12px color-mix(in srgb,var(--c) 0%,transparent),0 2px 6px rgba(9,30,66,.35)}}
.term{width:34px;height:34px;border-radius:50%;background:#0B63D6;border:3px solid #fff;box-shadow:0 0 0 2px #0B63D6,0 3px 8px rgba(9,30,66,.35);display:grid;place-items:center}
.term svg{width:50%;height:50%;fill:#fff}
.ocean{font-style:italic;font-size:15px;font-weight:500;color:#4C9FE6;white-space:nowrap;letter-spacing:.01em}
.leaflet-control-attribution{font-size:8.5px;background:rgba(255,255,255,.7)!important;border-radius:6px 0 0 0}
.tv .head{left:22px;height:58px;font-size:24px;font-weight:800}
.tv #map{top:58px;left:6px;right:6px;bottom:6px}
.tv .legend{top:24px;right:10px;height:56px;gap:26px;padding:0 22px;font-size:15px;border-radius:12px}
.tv .legend i{width:12px;height:12px}
.tv .ctl{display:none}
.tv .leaflet-tooltip.lbl{font-size:19px}
.tv .leaflet-tooltip.lbl.t{font-size:22px}
.tv .num{font-size:16px;line-height:22px;padding:1px 9px;border-radius:8px}
.tv .ocean{font-size:22px}
.tv .gare,.tv .term{border-width:4px}
.gare.sel{background:#7D142F;border-color:#7D142F;box-shadow:0 0 0 4px rgba(125,20,47,.28),0 1px 3px rgba(0,0,0,.25)}
.term.sel{box-shadow:0 0 0 2px #0B63D6,0 0 0 7px rgba(125,20,47,.45),0 3px 8px rgba(9,30,66,.35)}
.leaflet-tooltip.lbl.sel{color:#7D142F}
</style></head><body class="__CLASSE__">
<div class="card">
  <div class="head">__TITRE__</div>
  <div id="map"></div>
  <div class="legend">__LEGENDE__</div>
  <div class="ctl compass" id="nord" title="Recentrer la carte"><b>N</b><svg viewBox="0 0 24 24"><path d="M12 2 19.5 21 12 16.8 4.5 21z"/></svg></div>
  <div class="ctl zoom"><button id="zp" title="Zoom avant">+</button><button id="zm" title="Zoom arrière">−</button></div>
</div>
<script>
// Données de la carte : entre deux repères, pour que le bloc cliquable puisse les remplacer sans recharger la carte
let D = /*DONNEES-CARTE*/__DATA__/*FIN-DONNEES-CARTE*/;
const IC = {
  train: '<svg viewBox="0 0 24 24"><path d="' + D.p_train + '"/></svg>',
  avion: '<svg viewBox="0 0 24 24" style="transform:rotate(45deg)"><path d="' + D.p_avion + '"/></svg>'
};
const map = L.map('map', {zoomControl: false, scrollWheelZoom: false, zoomSnap: 0.1, zoomDelta: 0.5});
map.attributionControl.setPrefix(false);
L.tileLayer('https://{s}.basemaps.cartocdn.com/rastertiles/voyager_nolabels/{z}/{x}/{y}{r}.png',
  {subdomains: 'abcd', maxZoom: 18, attribution: '© OpenStreetMap · © CARTO'}).addTo(map);
const bornes = L.latLngBounds(D.trace);
const cadrer = () => map.fitBounds(bornes, {paddingTopLeft: [56 * D.k, 40 * D.k], paddingBottomRight: [64 * D.k, 22 * D.k]});
cadrer();
const icone = (html, w, h, ax, ay) => L.divIcon({html, className: '', iconSize: [w, h], iconAnchor: [ax ?? w / 2, ay ?? h / 2]});
// Clic qui filtre la page : la carte est affichée par le bloc cliquable, qui fournit parent.envoyerClic
const cliquer = v => { try { if (D.clic && parent.envoyerClic) parent.envoyerClic(v); } catch (e) { /* carte seule */ } };
L.marker(D.ocean, {icon: icone('<div class="ocean">Océan Atlantique</div>', 140, 20), interactive: false, keyboard: false}).addTo(map);
const cum = [0];
for (let i = 1; i < D.trace.length; i++) {
  const [a1, o1] = D.trace[i - 1], [a2, o2] = D.trace[i];
  cum.push(cum[i - 1] + Math.hypot(a2 - a1, (o2 - o1) * Math.cos(a1 * Math.PI / 180)));
}
const pkLL = pk => {
  const d = Math.max(0, Math.min(1, pk / D.pk_max)) * cum[cum.length - 1];
  for (let i = 1; i < cum.length; i++) if (d <= cum[i] || i === cum.length - 1) {
    const r = (d - cum[i - 1]) / ((cum[i] - cum[i - 1]) || 1), [a1, o1] = D.trace[i - 1], [a2, o2] = D.trace[i];
    return [a1 + (a2 - a1) * r, o1 + (o2 - o1) * r];
  }
};
// Deux voies : sens Dakar → AIBD côté nord, sens AIBD → Dakar côté sud (décalage en pixels)
const OFF = 4.5 * D.k, cote = sens => sens > 0 ? -OFF : OFF;
const normale = (a, b, q, px) => { const dx = b.x - a.x, dy = b.y - a.y, l = Math.hypot(dx, dy) || 1;
  return map.layerPointToLatLng(L.point(q.x - dy / l * px, q.y + dx / l * px)); };
const decale = (lls, px) => { const p = lls.map(ll => map.latLngToLayerPoint(ll));
  return p.map((q, i) => normale(p[Math.max(0, i - 1)], p[Math.min(p.length - 1, i + 1)], q, px)); };
const surVoie = (pk, sens) => { const lp = k => map.latLngToLayerPoint(pkLL(Math.max(0, Math.min(D.pk_max, k))));
  return normale(lp(pk - .3), lp(pk + .3), lp(pk), cote(sens)); };
const iconeTrain = (t, sens) => { const s = Math.round((t.sel ? 30 : 24) * D.k);
  return icone('<div class="tr' + (t.sel ? ' sel' : '') + '" style="background:' + t.c + ';--c:' + t.c + '">' + IC.train + '</div>' +
    '<span class="num ' + (sens > 0 ? 'n' : 's') + '" style="color:' + t.c + '">' + t.id + '</span>', s, s); };
// Mode réel : points de passage GTFS [secondes depuis l'affichage, PK], interpolés en continu
// (arrêts en gare compris) ; démonstration : aller-retour à vitesse commerciale, horloge accélérée × D.accel.
let T0 = performance.now();
const ecoule = () => (performance.now() - T0) / 1000;
const interp = (wp, s) => { if (!wp.length || s < wp[0][0] || s > wp[wp.length - 1][0]) return null;
  for (let i = 1; i < wp.length; i++) if (s <= wp[i][0]) { const a = wp[i - 1], b = wp[i];
    return a[1] + (b[1] - a[1]) * ((s - a[0]) / ((b[0] - a[0]) || 1)); }
  return wp[wp.length - 1][1]; };
const rotation = ph => { const L = D.pk_max, u = ((Date.now() / 3.6e6 * D.accel * D.v + ph) % (2 * L) + 2 * L) % (2 * L);
  return u < L ? [u, 1] : [2 * L - u, -1]; };
const etat = t => { if (!t.wp) return rotation(t.phase); const pk = interp(t.wp, ecoule()); return pk === null ? null : [pk, t.sens]; };
const theorique = t => { if (!t.wp) return null; const pk = interp(t.wp, ecoule() + t.retard_s); return pk === null ? null : [pk, t.sens]; };

// Ce qui dépend des données (gares choisies, couleurs des voies, trains) est dans une couche à part, redessinée
// à chaque actualisation : le fond de carte, le zoom et le cadrage choisis restent en place, sans clignotement.
const couche = L.layerGroup().addTo(map);
let fonds = [], voies = [], mobiles = [];
const tracer = () => {
  fonds.forEach(f => f.l.setLatLngs(decale(D.trace, cote(f.sens))));
  voies.forEach(v => v.segs.forEach((s, i) => s.setLatLngs(decale(D.troncons[i].pts, cote(v.sens)))));
};
map.on('zoomend', tracer);
const dessiner = () => {
  couche.clearLayers();
  D.gares.forEach(g => {
    const s = Math.round((g.term ? 34 : 13) * D.k), dim = ' style="width:' + s + 'px;height:' + s + 'px"';
    const sel = g.sel ? ' sel' : '';
    const html = g.term ? '<div class="term' + sel + '"' + dim + '>' + (g.avion ? IC.avion : IC.train) + '</div>' : '<div class="gare' + sel + '"' + dim + '></div>';
    const m = L.marker(g.ll, {icon: icone(html, s, s), keyboard: false, interactive: !!D.clic, zIndexOffset: g.term ? 400 : 0}).addTo(couche);
    const gauche = g.dir === 'left', bas = g.dir === 'bottom';
    m.bindTooltip(g.nom, {permanent: true, direction: gauche ? 'left' : (bas ? 'bottom' : 'top'),
      offset: gauche ? [-s / 2 - 2, -12] : (bas ? [0, s / 2 + 8] : [0, -(s / 2 + 8)]),
      className: 'lbl' + (g.term ? ' t' : '') + sel});
    if (D.clic) m.on('click', () => cliquer('gare:' + g.cle));
  });
  fonds = [1, -1].map(sens => ({sens, l: L.polyline([], {color: '#fff', weight: D.poids + 3.8, opacity: .9, interactive: false}).addTo(couche)}));
  voies = [1, -1].map(sens => ({sens, segs: D.troncons.map((t, i) => L.polyline([], {color: (sens > 0 ? D.cv.a : D.cv.r)[i],
    weight: D.poids, lineCap: 'round', lineJoin: 'round', interactive: false}).addTo(couche))}));
  tracer();
  T0 = performance.now();  // les points de passage reçus comptent depuis cet affichage
  mobiles = D.trains.map(t => {
    const [pk, sens] = etat(t) || [t.wp ? t.wp[0][1] : 0, t.sens || 1];
    const o = {t, sens};
    o.theo = t.theo_ecart ? L.marker(surVoie(pk, sens), {icon: icone('<div class="tr theo">' + IC.train + '</div>', 20 * D.k, 20 * D.k),
      interactive: false, keyboard: false, zIndexOffset: 850}).addTo(couche) : null;
    o.m = L.marker(surVoie(pk, sens), {icon: iconeTrain(t, sens), keyboard: false, zIndexOffset: t.sel ? 1200 : 900}).addTo(couche)
      .bindTooltip(() => '<b>' + t.id + '</b> · ' + (o.sens > 0 ? 'Dakar → AIBD' : 'AIBD → Dakar') +
        '<br>Écart : <b style="color:' + t.c + '">' + t.ecart + '</b>' + (D.clic ? '<br><i>Cliquer pour suivre ce train</i>' : ''),
        {direction: 'right', offset: [16, 0], className: 'tip'});
    if (D.clic) o.m.on('click', () => cliquer('train:' + t.cle));
    return o;
  });
};
dessiner();
// Actualisation sur place, appelée par le bloc cliquable avec les nouvelles données. Renvoie false si ce qui
// fixe le dessin de la carte a changé (tracé, échelle…) : le bloc recharge alors la carte entière.
const FIXES = ['p_train', 'p_avion', 'ocean', 'pk_max', 'accel', 'v', 'trace', 'troncons', 'poids', 'k', 'clic'];
window.majCarte = nouv => {
  if (!nouv || !Array.isArray(nouv.gares) || !Array.isArray(nouv.trains) || !nouv.cv) return false;
  if (FIXES.some(c => JSON.stringify(nouv[c]) !== JSON.stringify(D[c]))) return false;
  D = nouv;
  dessiner();
  return true;
};
const anim = () => {
  mobiles.forEach(o => {
    const e = etat(o.t);
    o.m.setOpacity(e ? 1 : 0);
    if (!e) { if (o.theo) o.theo.setOpacity(0); return; }
    const [pk, sens] = e;
    if (sens !== o.sens) { o.sens = sens; o.m.setIcon(iconeTrain(o.t, sens)); }
    o.m.setLatLng(surVoie(pk, sens));
    if (o.theo) {
      const th = o.t.wp ? theorique(o.t) : [Math.max(0, Math.min(D.pk_max, pk + sens * o.t.theo_ecart)), sens];
      o.theo.setOpacity(th ? 1 : 0);
      if (th) o.theo.setLatLng(surVoie(th[0], th[1]));
    }
  });
  requestAnimationFrame(anim);
};
requestAnimationFrame(anim);
document.getElementById('nord').onclick = cadrer;
document.getElementById('zp').onclick = () => map.zoomIn();
document.getElementById('zm').onclick = () => map.zoomOut();
addEventListener('resize', () => { map.invalidateSize(); cadrer(); });
</script></body></html>"""


LEG_SUIVI = ('<span><i style="background:#05A86F"></i>Position réelle</span><span><i style="background:#1B82FD"></i>Position théorique</span>'
             '<span><i style="background:#7D142F"></i>En retard</span><span><i style="background:#05A86F"></i>À l\'heure</span>'
             '<span><i style="background:#95B1C9"></i>Terminé</span>')
LEG_CHARGE = ('<span><i style="background:#fff;border:2px solid #0D3A86"></i>Gare</span>'
              '<span><i style="background:#05B877"></i>Train (position réelle)</span>'
              '<span><i style="background:#1B82FD"></i>Train (position théorique)</span>'
              '<span>Charge <b style="display:inline-block;width:64px;height:6px;border-radius:3px;'
              'background:linear-gradient(90deg,#2AA5E0,#22B07D,#F5A524,#F2711C,#7D142F)"></b></span>')


def html_carte(trains: list[dict], selection: str | None, couleurs: dict | None = None, legende: str = LEG_SUIVI,
               titre: str = "Réseau et position des trains", poids: float = 3.2,
               echelle: float = 1.0, a_venir: list[dict] | None = None, clic: bool = False,
               gare_sel: str | None = None) -> str:
    """Carte Leaflet (page HTML complète). clic : gares et trains cliquables (dans un bloc cliquable) ;
    gare_sel : gare mise en évidence."""
    t_sel = next((t for t in trains if t["id"] == selection), None)
    if couleurs is None:
        etats = etats_troncons(t_sel) if t_sel else ["cours"] * (len(GARES) - 1)
        actif, gris = [TRONCON_CARTE[e] for e in etats], ["#9DB4D3"] * len(etats)
        s = t_sel["sens"] if t_sel else 1
        couleurs = {"a": actif if s > 0 else gris, "r": actif if s < 0 else gris}
    donnees = dict(
        p_train=P_TRAIN, p_avion=P_AVION, ocean=OCEAN, pk_max=PKS[-1], accel=ACCELERATION,
        trace=[list(p) for p in TRACE], cv=couleurs, poids=poids, k=echelle, clic=clic,
        troncons=[dict(pts=sous_trace(PKS[i], PKS[i + 1])) for i in range(len(GARES) - 1)],
        gares=[dict(nom=esc(n), cle=n, sel=n == gare_sel, ll=point_pk(k), term=i in (0, len(GARES) - 1), avion=i == len(GARES) - 1 and "aibd" in _norm(n),
                    dir="left" if i == 0 else ("top" if i % 2 or len(GARES) <= 8 else "bottom")) for i, (n, k) in enumerate(GARES)],
        v=V_COMMERCIALE,
        trains=[dict(id=esc(t["id"]), cle=t["id"], phase=t.get("phase", 0), sel=t["id"] == selection, c=ROUGE if t["ecart"] >= SEUIL_RETARD else "#05B877",
                     ecart=ecart_txt(t), wp=t.get("wp"), sens=t["sens"], retard_s=t["ecart"] * 60,
                     theo_ecart=t["ecart"] * V_COMMERCIALE / 60 if t["id"] == selection and t["ecart"] > 0 else 0)
                for t in list(trains) + list(a_venir or [])],
    )
    return (CARTE_HTML.replace("__LEAFLET__", LEAFLET).replace("__POLICE__", POLICE_CSS)
            .replace("__TITRE__", titre).replace("__LEGENDE__", legende)
            .replace("__CLASSE__", "tv" if echelle > 1 else "")
            .replace("__DATA__", json.dumps(donnees, ensure_ascii=False).replace("</", "<\\/")))


# — Fréquentation —
RANGS = ["#17A97B", "#2563C9", "#F5A524", "#8429F8", "#E0306E"]
JOURS_C = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"]
ECHELLE = [(0, (126, 211, 160)), (.42, (246, 213, 92)), (.72, (245, 140, 60)), (1, (125, 20, 47))]
TOUTES = "Toutes les gares"
PREFIXE_GARE = "Gare · "
VERT_OK, ORANGE, GRIS = "#12B76A", "#C2570C", "#7F93B3"


def nb(n: float) -> str:
    return f"{n:,.0f}".replace(",", " ")


def pct(a: float, b: float) -> int:
    return round((a / b - 1) * 100) if b else 0


def graduation(vmax: float, n: int = 4) -> float:
    brut = max(vmax, 1) / n
    mag = 10 ** math.floor(math.log10(brut))
    return next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= brut)


def couleur_echelle(v: float) -> str:
    for (a, ca), (b, cb) in zip(ECHELLE, ECHELLE[1:]):
        if v <= b:
            r = (v - a) / (b - a)
            return "#" + "".join(f"{round(x + (y - x) * r):02x}" for x, y in zip(ca, cb))
    return "#7d142f"


def niveau(p: float) -> str:
    for seuil, c in ((85, ROUGE), (70, "#F2711C"), (55, "#F5A524"), (45, "#B9C23A"), (30, "#22B07D")):
        if p >= seuil:
            return c
    return "#2AA5E0"


def compact(v: float) -> str:
    if v >= 1e6:
        return dec(v / 1e6) + " M"
    if 1e3 <= v < 1e4:
        return dec(round(v / 1e3, 1)) + " k"
    return f"{v / 1e3:.0f} k" if v >= 1e3 else nb(v)


def hh(d: datetime) -> str:
    return f"{d:%H}h{d:%M}"


def esc(s) -> str:
    return _html.escape(str(s))


# — Fréquentation : accès aux données (communs aux modes réel et démonstration) —
def maintenant() -> datetime:
    """Heure locale de Dakar (UTC + décalage de parametres.toml), sans fuseau, à la seconde.
    Pour les essais, la variable d'environnement FREQ_HEURE_SIMULEE (« 2026-11-03 08:15:00 ») fixe l'heure."""
    simulee = os.environ.get("FREQ_HEURE_SIMULEE")
    if simulee:
        return datetime.fromisoformat(simulee).replace(microsecond=0)
    return (datetime.now(timezone.utc) + timedelta(hours=PARAM.decalage_utc_heures)).replace(tzinfo=None, microsecond=0)


def minuit(j: date) -> datetime:
    return datetime.combine(j, dtime())


def _gares_demo() -> pd.DataFrame:
    zone_de = {g: z for z, lst in ZONES_DEMO.items() for g in lst}
    return pd.DataFrame([dict(gare=n, ordre=i + 1, zone=zone_de.get(n), latitude=point_pk(k)[0], longitude=point_pk(k)[1])
                         for i, (n, k) in enumerate(GARES)])


@lru_cache(maxsize=1)
def _evenements_demo_df() -> pd.DataFrame:
    """Événements de démonstration, sous la forme que renvoie la table ref_evenements (noms des fichiers d'images)."""
    champs = ("code", "libelle", "libelle_court", "categorie", "date_debut", "date_fin", "gares",
              "heure_ouverture", "heure_fermeture", "objectif", "image", "embleme")
    return pd.DataFrame([{k: e[k] for k in champs} for e in EVENEMENTS_DEMO])


def source():
    """Source des chiffres : SQL Server en mode réel, modèle simulé en mode démonstration."""
    if REEL:
        return SourceSQL(PARAM)
    return SourceDemo(_gares_demo(), flux_h, attendu_h, maintenant, _evenements_demo_df())


# Mise en cache : « cle » change avec le mode et le contenu des fichiers SQL (cache vidé dès qu'ils changent).
# Une erreur n'est jamais mise en cache : la requête est retentée au rafraîchissement suivant.
@st.cache_data(ttl=3600, show_spinner=False, max_entries=8)
def d_gares(cle: str) -> pd.DataFrame:
    return source().gares()


@st.cache_data(ttl=60, show_spinner=False, max_entries=8)
def d_derniere(cle: str, jour: date) -> datetime | None:
    """Dernière validation des 3 derniers jours (pour dire « hier à 23h58 » quand rien n'est encore arrivé aujourd'hui)."""
    return source().derniere_validation(minuit(jour - timedelta(days=3)), maintenant() + timedelta(hours=1))


@st.cache_data(ttl=300, show_spinner=False, max_entries=48)
def d_fenetres(cle: str, fenetres: tuple) -> pd.DataFrame:
    return source().fenetres(list(fenetres))


@st.cache_data(ttl=300, show_spinner=False, max_entries=48)
def d_horaire_recent(cle: str, debut: datetime, fin: datetime) -> pd.DataFrame:
    return source().horaire(debut, fin)


@st.cache_data(ttl=6 * 3600, show_spinner=False, max_entries=32)
def d_horaire_historique(cle: str, debut: datetime, fin: datetime) -> pd.DataFrame:
    return source().horaire(debut, fin)


@st.cache_data(ttl=3600, show_spinner=False, max_entries=64)
def d_journalier(cle: str, debut: datetime, fin: datetime) -> pd.DataFrame:
    return source().journalier(debut, fin)


@st.cache_data(ttl=1800, show_spinner=False, max_entries=16)
def d_previsions(cle: str, debut: datetime, fin: datetime) -> pd.DataFrame:
    return source().previsions(debut, fin)


# — Événements (table ref_evenements ; liste EVENEMENTS_DEMO en démonstration) —
# catégorie → (pictogramme, nom générique)
CATEGORIES = {"sport": ("trophee", "Événement sportif"), "culture": ("musique", "Événement culturel"),
              "religieux": ("calendrier", "Événement religieux"), "autre": ("calendrier", "Événement")}


@dataclass(frozen=True)
class Evenement:
    code: str
    libelle: str                    # « JOJ Dakar 2026 »
    court: str                      # « JOJ » : menu, pastilles
    categorie: str                  # sport, culture, religieux, autre
    debut: date                     # premier jour
    fin: date                       # dernier jour (compris)
    gares: tuple = ()               # gares du site de l'événement (vide = tout le réseau)
    horaires: tuple | None = None   # (ouverture, fermeture) du service pendant l'événement, dans la journée (24 au plus) ;
                                    # None = horaires habituels
    fin_service: int = 0            # vraie fin de service si elle passe minuit : 26 = 02h le lendemain ; 0 sinon
    objectif: int = 0               # voyageurs (entrées) attendus sur toute la durée ; 0 = pas d'objectif
    image: str = ""                 # bannière (adresse « data: ») ; vide = bannière habituelle
    embleme: str = ""               # petit logo (adresse « data: ») ; vide = aucun

    def en_cours(self, jour: date) -> bool:
        return self.debut <= jour <= self.fin

    @property
    def nb_jours(self) -> int:
        return (self.fin - self.debut).days + 1

    @property
    def icone(self) -> str:
        return CATEGORIES.get(self.categorie, CATEGORIES["autre"])[0]

    def jours(self) -> list[date]:
        return [self.debut + timedelta(days=i) for i in range(self.nb_jours)]


_SIGNATURES = ((b"\x89PNG", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"))


def _image_data(brut, hauteur_max: int = 440) -> str:
    """Image (octets d'un fichier PNG, JPEG, GIF, WebP) → adresse « data: » affichable dans la page.
    Une image très grande est réduite avec Pillow, pour ne pas alourdir chaque page."""
    if not isinstance(brut, (bytes, bytearray, memoryview)):  # cellule vide (None, NaN, NA)
        return ""
    brut = bytes(brut)
    if not brut:
        return ""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(brut))
        fmt = (im.format or "").upper()
        if im.height > hauteur_max or len(brut) > 400_000 or fmt not in ("PNG", "JPEG", "GIF", "WEBP"):
            im.thumbnail((hauteur_max * 8, hauteur_max))
            sortie = io.BytesIO()
            if im.mode in ("RGBA", "LA", "P"):
                im.save(sortie, "PNG", optimize=True)
                fmt = "PNG"
            else:
                im.convert("RGB").save(sortie, "JPEG", quality=88)
                fmt = "JPEG"
            brut = sortie.getvalue()
        mime = f"image/{fmt.lower()}"
    except Exception:  # Pillow absent ou image illisible : type deviné d'après les premiers octets
        mime = next((m for sig, m in _SIGNATURES if brut.startswith(sig)), None)
        if mime is None and brut[:4] == b"RIFF" and brut[8:12] == b"WEBP":
            mime = "image/webp"
        if mime is None or len(brut) > 2_000_000:
            JOURNAL.warning("Image d'événement ignorée : format non reconnu ou fichier de plus de 2 Mo.")
            return ""
    return f"data:{mime};base64,{base64.b64encode(brut).decode()}"


_IMAGES_SIGNALEES: set = set()  # problèmes d'images déjà écrits dans le journal (une fois chacun)


def _image_fichier(nom, hauteur_max: int = 440) -> str:
    """Image d'un événement, lue d'après son nom dans la table (dossier des images du serveur, puis
    assets/evenements/) → adresse « data: ».
    Fichier absent ou nom refusé : chaîne vide (bannière habituelle), et une ligne dans le journal."""
    chemin, probleme = image_evenement(nom, PARAM.dossier_images_serveur)
    if chemin is None:
        if probleme and probleme not in _IMAGES_SIGNALEES:
            _IMAGES_SIGNALEES.add(probleme)
            JOURNAL.warning("Image d'événement non affichée : %s", probleme)
        return ""
    try:
        return _image_data(chemin.read_bytes(), hauteur_max)
    except OSError as e:
        JOURNAL.warning("Image d'événement illisible (%s) : %s", chemin.name, e)
        return ""


@st.cache_resource(ttl=600, show_spinner=False, max_entries=8)
def d_evenements(cle: str, debut: date, fin: date) -> tuple:
    """Événements qui touchent [debut, fin], relus au plus toutes les 10 minutes (images relues dans leurs fichiers).
    Objets non modifiables, partagés sans copie entre les visiteurs."""
    df = source().evenements(debut, fin)
    out = []
    for r in df.itertuples(index=False):
        o, f = r.heure_ouverture, r.heure_fermeture
        ok = pd.notna(o) and pd.notna(f) and 0 <= o < f <= FERMETURE_MAX  # 26 = 02h le lendemain
        hor = (int(o), min(int(f), 24)) if ok else None
        fin_nuit = int(f) if ok and f > 24 else 0
        out.append(Evenement(
            code=r.code, libelle=r.libelle, court=r.libelle_court or r.libelle, categorie=r.categorie or "autre",
            debut=r.date_debut, fin=r.date_fin, gares=tuple(g.strip() for g in re.split(r"[;,]", r.gares or "") if g.strip()),
            horaires=hor, fin_service=fin_nuit, objectif=int(r.objectif or 0), image=_image_fichier(r.image),
            embleme=_image_fichier(r.embleme, 300)))
    return tuple(out)


_ECHEC_EVT: dict = {}  # dernière lecture des événements en échec : on ne la retente qu'au bout d'une minute
_MEMO_EVT: dict = {}   # dernier résultat, réutilisé quelques secondes (la fonction est appelée souvent pendant un affichage)


def evenements() -> tuple:
    """Événements proches de la date du jour (en cours, à venir ou terminés depuis peu)."""
    if not PARAM.evt_afficher or ERREUR_PARAMETRES:
        return ()
    J, maint_ = maintenant().date(), datetime.now()
    memo = _MEMO_EVT.get("v")
    if memo and memo[0] == J and (maint_ - memo[1]).total_seconds() < 5:
        return memo[2]
    if _ECHEC_EVT and (maint_ - _ECHEC_EVT["quand"]).total_seconds() < 60:
        return ()
    try:
        r = d_evenements(PARAM.signature(), J - timedelta(days=PARAM.evt_jours_apres + 1),
                         J + timedelta(days=PARAM.evt_jours_avant + 2))
    except ErreurDonnees as e:
        if not _ECHEC_EVT:
            JOURNAL.error("Événements non lus : %s | %s | %s", e.titre, e.detail, e.conseil)
        _ECHEC_EVT.update(quand=maint_, erreur=e)
        return ()
    _ECHEC_EVT.clear()
    _MEMO_EVT["v"] = (J, maint_, r)
    return r


HISTORIQUE_EVT_JOURS = 730  # onglets réaffichés et page Comparaison : événements commencés depuis deux ans au plus
_ECHEC_HIST: dict = {}


def evenements_historique() -> tuple:
    """Événements commencés depuis deux ans au plus, ou à venir dans la période de l'onglet (relus au plus toutes les
    10 minutes, comme les autres). Servent aux onglets d'événements terminés et à la page Comparaison."""
    if ERREUR_PARAMETRES:
        return ()
    J, maint_ = maintenant().date(), datetime.now()
    if _ECHEC_HIST and (maint_ - _ECHEC_HIST["quand"]).total_seconds() < 60:
        return ()
    try:
        r = d_evenements(PARAM.signature(), J - timedelta(days=HISTORIQUE_EVT_JOURS),
                         J + timedelta(days=PARAM.evt_jours_avant + 2))
    except ErreurDonnees as e:
        if not _ECHEC_HIST:
            JOURNAL.error("Événements passés non lus : %s | %s | %s", e.titre, e.detail, e.conseil)
        _ECHEC_HIST.update(quand=maint_, erreur=e)
        return ()
    _ECHEC_HIST.clear()
    return r


def evt_par_code(code: str) -> Evenement | None:
    return next((e for e in evenements_historique() if e.code == code), None)


def evenement_actif(J: date | None = None) -> Evenement | None:
    """Événement mis en avant (onglet, bannière, résumé) : celui en cours, sinon le prochain
    (dans les N jours), sinon le dernier terminé (depuis moins de N jours)."""
    J = J or maintenant().date()
    proches = [e for e in evenements() if e.debut - timedelta(days=PARAM.evt_jours_avant) <= J
               <= e.fin + timedelta(days=PARAM.evt_jours_apres)]
    en_cours = [e for e in proches if e.en_cours(J)]
    a_venir = [e for e in proches if e.debut > J]
    if en_cours:
        return min(en_cours, key=lambda e: e.debut)
    if a_venir:
        return min(a_venir, key=lambda e: e.debut)
    return max(proches, key=lambda e: e.fin) if proches else None


def evenement_du_jour(jour: date) -> Evenement | None:
    """Événement en cours ce jour-là (le plus ancien s'il y en a plusieurs)."""
    return next((e for e in sorted(evenements(), key=lambda x: x.debut) if e.en_cours(jour)), None)


def horaires(jour: date) -> tuple[int, int]:
    """Heures d'ouverture et de fermeture du service ce jour-là : celles de l'événement en cours
    s'il en précise (7 j/7), sinon les horaires habituels du jour de la semaine."""
    plages = [e.horaires for e in evenements() if e.horaires and e.en_cours(jour)]
    if plages:
        return min(o for o, _ in plages), max(f for _, f in plages)
    return HORAIRES_NORMAUX[jour.weekday()]


def statut_evt(e: Evenement, jour: date) -> str:
    if jour < e.debut:
        return f"J-{(e.debut - jour).days}"
    if jour <= e.fin:
        return f"Jour {(jour - e.debut).days + 1}/{e.nb_jours}"
    return "Terminé"


def html_alerte_evenements() -> str:
    """Bandeau discret quand la table des événements n'a pas pu être lue (le reste de la page s'affiche)."""
    e = _ECHEC_EVT.get("erreur")
    if not e:
        return ""
    detail = (f" ({esc(e.titre)} : {esc(e.detail)})" if PARAM.afficher_details_erreurs
              else " (le détail est écrit dans le journal du serveur)")
    return (f'<div class="tb-sim"><b>!</b><span>Événements non affichés : la lecture de la table des événements '
            f'(sql/5_evenements.sql) a échoué{detail}. Les autres chiffres de la page ne sont pas concernés.</span></div>')


def _par_gare(df: pd.DataFrame, colonne: str) -> dict:
    """{valeur de « colonne » : {gare : {"E": n, "S": n}}}"""
    out: dict = {}
    for k, g, s, n in zip(df[colonne], df["gare"], df["sens"], df["nb"]):
        out.setdefault(k, {}).setdefault(g, {"E": 0.0, "S": 0.0})[s] += float(n)
    return out


def _somme(par_gare: dict, gares, sens: str = "ES") -> float:
    return sum(par_gare.get(g, {}).get(s, 0.0) for g in gares for s in sens)


def _par_jour(df: pd.DataFrame, gares, sens: str = "E") -> dict:
    """{jour : total} sur les gares et le sens demandés (gares=None : toutes)."""
    if df.empty:
        return {}
    m = df["sens"].isin(list(sens))
    if gares is not None:
        m &= df["gare"].isin(list(gares))
    return {j: float(v) for j, v in df[m].groupby("jour")["nb"].sum().items()}


def fin_nuit(jour: date) -> int:
    """Heure, après minuit, jusqu'à laquelle le service de la veille continue (événement fini à 02h → 2) ; 0 sinon."""
    veille = jour - timedelta(days=1)
    return max((e.fin_service - 24 for e in evenements() if e.fin_service > 24 and e.en_cours(veille)), default=0)


def en_service(d: datetime) -> bool:
    o, f = horaires(d.date())
    h = d.hour + d.minute / 60
    return o <= h < f or h < fin_nuit(d.date())  # ou nuit prolongée par l'événement de la veille


def perimetres(gares_df: pd.DataFrame, vus: list[str]) -> tuple[dict, list[str]]:
    """Choix du filtre : toutes les gares, les zones, puis chaque gare. Renvoie aussi les avertissements."""
    connues = list(gares_df["gare"])
    noms = connues + [g for g in vus if g not in set(connues)]  # gares présentes dans les validations seulement
    opts, zones, avert = {TOUTES: noms}, {}, []
    for g, z in zip(gares_df["gare"], gares_df["zone"]):
        if isinstance(z, str) and z.strip():
            zones.setdefault(z.strip(), []).append(g)
    for z, lst in PARAM.zones.items():  # zones de parametres.toml (prioritaires)
        inconnues = [g for g in lst if g not in noms]
        if inconnues:
            avert.append(f"parametres.toml, zone « {z} » : gare inconnue " + ", ".join(f"« {g} »" for g in inconnues)
                         + ". Écrire les noms exactement comme dans sql/3_gares.sql.")
        zones[z] = [g for g in noms if g in lst]
    for z, lst in zones.items():
        if lst:
            opts[z if z.lower().startswith("zone") else f"Zone {z}"] = lst
    if len(noms) > 1:
        opts.update({PREFIXE_GARE + g: [g] for g in noms})
    return opts, avert


def freq_base() -> dict:
    """Chiffres communs à toute la page, quel que soit le périmètre choisi.

    Heure de référence = dernière validation reçue aujourd'hui (les validations arrivent par lots toutes
    les 30 minutes) : les comparaisons « à la même heure » se font toutes à cette heure-là.
    """
    cle, now = PARAM.signature(), maintenant()
    J, N = now.date(), PARAM.semaines_reference
    gares_df = d_gares(cle)
    der = d_derniere(cle, J)
    du_jour = der is not None and der.date() == J
    if du_jour:
        t_ref = min(der, now)
        t_sup = t_ref + timedelta(seconds=1)  # fin (exclue) des intervalles : la dernière validation est comptée
    else:  # aucune validation aujourd'hui : on raisonne sur l'heure actuelle (arrondie à la minute pour le cache)
        t_ref = now
        t_sup = now.replace(second=0) + timedelta(minutes=1)
    m0 = minuit(J)
    fen = (("jour", m0, t_sup), ("veille", m0 - timedelta(days=1), t_sup - timedelta(days=1)),
           ("m30", t_sup - timedelta(minutes=30), t_sup), ("m60", t_sup - timedelta(minutes=60), t_sup),
           *((f"s{k}", t_sup - timedelta(days=7 * k, minutes=60), t_sup - timedelta(days=7 * k)) for k in range(1, N + 1)),
           # même lot de 30 min, les mêmes jours des semaines précédentes : tendance de chaque gare
           *((f"q{k}", t_sup - timedelta(days=7 * k, minutes=30), t_sup - timedelta(days=7 * k)) for k in range(1, N + 1)))
    F = _par_gare(d_fenetres(cle, fen), "fenetre")
    opts, avert = perimetres(gares_df, sorted({g for d in F.values() for g in d}))
    ouv, ferm = horaires(J)
    service = en_service(now)
    ouvert_depuis = (now - (m0 + timedelta(hours=ouv))).total_seconds() / 60
    age = (now - t_ref).total_seconds() / 60 if du_jour else None
    en_retard = REEL and service and ouvert_depuis > PARAM.alerte_retard_minutes and (
        age is None or age > PARAM.alerte_retard_minutes)
    return dict(cle=cle, now=now, J=J, N=N, der=der, du_jour=du_jour, t_ref=t_ref, t_sup=t_sup, F=F,
                options=opts, avert=avert, ouv=ouv, ferm=ferm, service=service, en_retard=en_retard)


def etat_donnees(b: dict | None, erreur: bool = False) -> tuple[str, str]:
    """Libellé et couleur de l'indicateur de fraîcheur affiché dans l'en-tête."""
    if not REEL:
        return ETAT_DEMO
    if erreur or b is None:
        return "Lecture des données impossible", ROUGE
    der, now = b["der"], b["now"]
    if der is None:
        quand = "aucune validation reçue aujourd'hui"
    elif der.date() == now.date():
        quand = f"dernière validation reçue à {hh(der)}"
    elif der.date() == now.date() - timedelta(days=1):
        quand = f"dernière validation reçue hier à {hh(der)}"
    else:
        quand = f"dernière validation reçue le {der:%d/%m} à {hh(der)}"
    if b["en_retard"]:
        return f"Données en retard · {quand}", ORANGE
    if not b["service"]:
        return f"Service fermé · {quand}", GRIS
    return quand[0].upper() + quand[1:], VERT_OK


JOURNAL = logging.getLogger("frequentation")


@st.cache_resource(show_spinner=False)
def _avertissements_signales() -> set:
    return set()  # partagé par tout le serveur : chaque avertissement n'est écrit qu'une fois dans le journal


for _a in PARAM.avertissements:  # réglage de la page d'admin refusé, ancienne section de parametres.toml…
    if _a not in _avertissements_signales():
        _avertissements_signales().add(_a)
        JOURNAL.warning("Réglages : %s", _a)


def _reglages_a_jour() -> None:
    """Un réglage a changé dans la page d'admin depuis le dernier affichage complet : toute la page se refait (logo,
    menu, horaires…) sans attendre un clic, écrans TV compris. Coût : la date d'un fichier, à chaque rafraîchissement."""
    if ERREUR_PARAMETRES is None and jeton_reglages_tdb(PARAM) != PARAM.reglages_jeton:
        st.rerun()


def html_erreur(titre: str, detail: str = "", conseil: str = "", entete: str = "Lecture des données impossible") -> str:
    """Carte d'erreur. Sécurité : le détail technique (serveur, base, message SQL) n'est montré aux visiteurs
    que si [securite] afficher_details_erreurs = true ; il est toujours écrit dans le journal du serveur."""
    JOURNAL.error("%s | %s | %s", titre, detail, conseil)
    if not PARAM.afficher_details_erreurs:
        detail, conseil = "", ("Le détail est enregistré dans le journal du serveur "
                            "(Linux : journalctl -u frequentation-gares ; Windows : logs\\streamlit.log).")
    pre = f"<pre>{esc(detail).replace(chr(10), '<br>')}</pre>" if detail else ""  # sauts de ligne gardés par md()
    cons = f'<div class="tb-err-c">{esc(conseil)}</div>' if conseil else ""
    return (f'<div class="tb-card tb-err"><div class="tb-err-h"><b>!</b>{esc(entete)}</div>'
            f'<div class="tb-err-t">{esc(titre)}</div>{pre}{cons}'
            f'<div class="tb-err-c">Les chiffres concernés ne s\'affichent pas tant que ce problème n\'est pas réglé : '
            f'l\'application ne remplace jamais les vraies données par des chiffres simulés. '
            f'Le script <b>verifier_installation.py</b> aide à trouver la cause.</div></div>')


def cible_txt(perimetre: str, G: list[str]) -> str:
    if perimetre == TOUTES:
        return "toutes les gares"
    return perimetre[len(PREFIXE_GARE):] if perimetre.startswith(PREFIXE_GARE) else perimetre


def freq_heure(b: dict, h: int) -> dict:
    """Chiffres de l'heure h d'aujourd'hui (filtre « Heure »), par gare et par sens : réel si l'heure est
    passée ou en cours, prévision du modèle si elle est à venir. Références : la veille à la même heure,
    et la même heure du même jour de semaine (médiane des N semaines précédentes)."""
    cle, J, N, t_ref = b["cle"], b["J"], b["N"], b["t_ref"]
    debut = minuit(J) + timedelta(hours=h)
    statut = "reel" if debut + timedelta(hours=1) <= t_ref else ("en_cours" if debut <= t_ref else "prevu")
    frac = min(1.0, max(0.0, (t_ref - debut).total_seconds() / 3600)) if statut == "en_cours" else 1.0
    tous = b["options"][TOUTES]

    def heure_de(df: pd.DataFrame, jour: date) -> dict:
        out = {g: {"E": 0.0, "S": 0.0} for g in tous}
        if not df.empty:
            d = df[(df["jour"] == jour) & (df["heure"] == h)]
            for g, s_, v in zip(d["gare"], d["sens"], d["nb"]):
                out.setdefault(g, {"E": 0.0, "S": 0.0})[s_] += float(v)
        return out

    hist = d_horaire_historique(cle, minuit(J - timedelta(days=7 * N)), minuit(J))
    jours_ok = set(hist["jour"]) if not hist.empty else set()
    df_p = d_previsions(cle, *plage_previsions(J))
    prev = {g: {"E": 0.0, "S": 0.0} for g in tous}
    a_prev = False
    if not df_p.empty:
        d = df_p[df_p["date_heure"] == pd.Timestamp(debut)]
        a_prev = not d.empty
        for g, s_, v in zip(d["gare"], d["sens"], d["nb"]):
            prev.setdefault(g, {"E": 0.0, "S": 0.0})[s_] += float(v)
    reel = heure_de(d_horaire_recent(cle, minuit(J), b["t_sup"]), J) if statut != "prevu" else None
    par_jour = [heure_de(hist, J - timedelta(days=7 * k)) for k in range(1, N + 1) if J - timedelta(days=7 * k) in jours_ok]
    hab = {g: {s_: median([p.get(g, {}).get(s_, 0.0) for p in par_jour]) if par_jour else 0.0 for s_ in "ES"} for g in tous}
    return dict(h=h, statut=statut, frac=frac, debut=debut, val=reel if reel is not None else prev, prev=prev, a_prev=a_prev,
                hier=heure_de(hist, J - timedelta(days=1)), a_hier=(J - timedelta(days=1)) in jours_ok, hab=hab, a_hab=bool(par_jour))


def lib_heure(fh: dict, court: bool = False) -> str:
    """« 08h–09h », suivi de « en cours » ou « prévu »."""
    h = fh["h"]
    txt = f"{h % 24:02d}h–{(h + 1) % 24:02d}h"
    if court:
        return txt
    return txt + {"reel": "", "en_cours": ", en cours", "prevu": ", prévu"}[fh["statut"]]


def html_freq_cartes(b: dict, G: list[str], perimetre: str, fh: dict | None = None) -> str:
    if fh:  # filtre « Heure » : les 4 indicateurs portent sur cette heure-là
        somme = lambda d, s_: sum(d.get(g, {}).get(s_, 0.0) for g in G)
        E, S, k = somme(fh["val"], "E"), somme(fh["val"], "S"), fh["frac"]
        lib = f"<em>({lib_heure(fh)})</em>"
        rouge_ = lambda v: f'<span style="color:{ROUGE}">{v}</span>'

        def vs_hier_h(v: float, ref: float) -> str:
            if not fh["a_hier"] or ref <= 0:
                return '<span class="sm">pas de données hier à cette heure</span>'
            return _delta(pct(v, ref), " %") + '<span class="sm">vs. hier à la même heure</span>'

        P, hab = somme(fh["prev"], "E"), somme(fh["hab"], "E") * k
        e_en_cours = evenement_du_jour(b["J"])
        if not fh["a_prev"]:
            k3 = '<span class="sm">pas de prévision pour cette heure</span>'
        elif fh["statut"] == "prevu":
            k3 = f'<span class="sm">{"effet " + esc(e_en_cours.court) + " compris" if e_en_cours else "modèle de prévision"}</span>'
        else:
            k3 = _delta(pct(E, P * k), " %") + f'<span class="sm">écart du réel{", à date" if k < 1 else ""} vs. prévu</span>'
        k4 = (_delta(pct(E, hab), " %") + f'<span class="sm">même heure, un {JOURS_LONG[b["J"].weekday()]} habituel</span>'
              if fh["a_hab"] and hab > 0 else '<span class="sm">pas de référence habituelle</span>')
        return '<div class="tb-kpis">' + "".join([
            carte_kpi("entree", "#D9F5EA", "#12B97A", f"Entrées {lib}", rouge_(nb(E)), vs_hier_h(E, somme(fh["hier"], "E") * k)),
            carte_kpi("sortie", "#E3F0FE", "#0A6CF5", f"Sorties {lib}", rouge_(nb(S)), vs_hier_h(S, somme(fh["hier"], "S") * k)),
            carte_kpi("horloge", "#F6E5EA", ROUGE, f"Prévision du modèle <em>({lib_heure(fh, True)})</em>",
                      nb(P) if fh["a_prev"] else "—", k3),
            carte_kpi("groupe", "#E3F0FE", "#0A66F0", "Voyageurs <em>(vs. semaine habituelle)</em>",
                      f'{"+" if pct(E, hab) > 0 else ""}{pct(E, hab)} %' if fh["a_hab"] and hab > 0 else "—", k4),
        ]) + "</div>"
    return _html_freq_cartes(b, G, perimetre)


def _html_freq_cartes(b: dict, G: list[str], perimetre: str) -> str:
    F = b["F"]
    jour, veille = F.get("jour", {}), F.get("veille", {})
    E, S = _somme(jour, G, "E"), _somme(jour, G, "S")
    e15, s15 = _somme(F.get("m30", {}), G, "E"), _somme(F.get("m30", {}), G, "S")
    rythme = _somme(F.get("m60", {}), G, "E")  # voyageurs = entrées (une sortie est le même voyageur)
    habituel = semaine_habituelle(b, G)
    cumul = f"cumul depuis {b['ouv']:02d}h00"
    rouge = lambda v: f'<span style="color:{ROUGE}">{v}</span>'

    def vs_hier(v: float, ref: float) -> str:
        if ref <= 0:  # pas de validations hier à la même heure : aucune comparaison à faire
            return '<span class="sm">pas de données hier à cette heure</span>'
        return _delta(pct(v, ref), " %") + '<span class="sm">vs. hier à la même heure</span>'

    comp = (_delta(pct(rythme, habituel), " %") + '<span class="sm">vs. semaine habituelle</span>'
            if habituel else '<span class="sm">pas de référence habituelle à cette heure</span>')
    return '<div class="tb-kpis">' + "".join([
        carte_kpi("entree", "#D9F5EA", "#12B97A", f"Entrées <em>({cumul})</em>", rouge(nb(E)), vs_hier(E, _somme(veille, G, "E"))),
        carte_kpi("sortie", "#E3F0FE", "#0A6CF5", f"Sorties <em>({cumul})</em>", rouge(nb(S)), vs_hier(S, _somme(veille, G, "S"))),
        carte_kpi("horloge", "#F6E5EA", ROUGE, "Dernier lot reçu <em>(fenêtre 30 min)</em>",
                  f'<span class="tb-kpi-2"><span>{nb(e15)}<small>entrées</small></span><span>{nb(s15)}<small>sorties</small></span></span>',
                  f'<span class="sm">{esc(cible_txt(perimetre, G))} · jusqu\'à {hh(b["t_ref"])}</span>'),
        carte_kpi("groupe", "#E3F0FE", "#0A66F0", "Voyageurs <em>(dernière heure reçue)</em>", nb(rythme),
                  comp + f'<span class="sm"> · entrées jusqu\'à {hh(b["t_ref"])}</span>'),
    ]) + "</div>"


def semaine_habituelle(b: dict, G: list[str]) -> float | None:
    """Voyageurs (entrées) des 60 mêmes minutes, les mêmes jours des semaines précédentes (médiane).
    Une semaine sans aucune validation sur tout le réseau (données absentes) est écartée."""
    vals = [_somme(b["F"].get(f"s{k}", {}), G, "E") for k in range(1, b["N"] + 1)
            if _somme(b["F"].get(f"s{k}", {}), b["options"][TOUTES]) > 0]
    return median(vals) if vals else None


def plage_previsions(J: date) -> tuple[datetime, datetime]:
    """Une seule plage de prévisions pour toute la page (même requête en cache pour tous les blocs) :
    aujourd'hui et demain, plus toute la période de l'événement mis en avant."""
    debut, fin = J, J + timedelta(days=2)
    e = evenement_actif(J)
    if e:
        debut, fin = min(debut, e.debut), max(fin, e.fin + timedelta(days=1))
    return minuit(debut), minuit(fin)


def previsions_par_heure(b: dict, G: list[str], sens: str = "E") -> dict:
    """{début d'heure : (nb, nb_bas, nb_haut)} sommés sur les gares du périmètre."""
    df = d_previsions(b["cle"], *plage_previsions(b["J"]))
    if df.empty:
        return {}
    d = df[df["sens"].isin(list(sens)) & df["gare"].isin(list(G))]
    if d.empty:
        return {}
    g = d.groupby("date_heure")[["nb", "nb_bas", "nb_haut"]].sum(min_count=1)
    return {pd.Timestamp(t).to_pydatetime(): (float(r.nb), r.nb_bas, r.nb_haut) for t, r in g.iterrows()}


def survol(x: float, demi: float, haut: float, bas: float, W: float, titre: str, lignes: list[tuple], clic: str = "",
           aide: str = "") -> str:
    """Zone de survol d'un graphique SVG, sans JavaScript : une bande verticale invisible ; au survol,
    un trait repère et une bulle avec les valeurs apparaissent (règles .tb-svg .hv dans la feuille de style).
    lignes = [(couleur, libellé, valeur), …] ; une valeur None est omise.
    clic : valeur renvoyée quand on clique sur la bande (bloc cliquable) ; aide : texte lu par les lecteurs d'écran."""
    lignes = [(c, l, v) for c, l, v in lignes if v is not None]
    if not lignes:
        return ""
    larg = max([len(titre)] + [len(l) + len(v) + 3 for _, l, v in lignes]) * 6.2 + 26
    h = 22 + 16 * len(lignes)
    bx = x + 12 if x + 12 + larg <= W - 2 else max(2.0, x - 12 - larg)
    by = haut + 2
    corps = "".join(
        f'<circle cx="{bx + 14:.1f}" cy="{by + 16 + 16 * (i + 1) - 4:.1f}" r="4" fill="{c}" stroke="#fff" stroke-width="1"/>'
        f'<text x="{bx + 24:.1f}" y="{by + 16 + 16 * (i + 1):.1f}" fill="#fff">{esc(l)} : '
        f'<tspan font-weight="800">{esc(v)}</tspan></text>' for i, (c, l, v) in enumerate(lignes))
    attrs = f' data-clic="{esc(clic)}" aria-label="{esc(aide or titre)}"' if clic else ""
    return (f'<g class="hv"{attrs}><rect class="zone" x="{x - demi:.1f}" y="{haut}" width="{2 * demi:.1f}" height="{bas - haut:.1f}"/>'
            f'<line class="gd" x1="{x:.1f}" x2="{x:.1f}" y1="{haut}" y2="{bas:.1f}" stroke="#0B1F55" stroke-dasharray="2 2"/>'
            f'<g class="tip"><rect x="{bx:.1f}" y="{by:.1f}" width="{larg:.1f}" height="{h}" rx="7" fill="#0B1F55" opacity=".94"/>'
            f'<text x="{bx + 12:.1f}" y="{by + 16:.1f}" fill="#fff" font-weight="800">{esc(titre)}</text>{corps}</g></g>')


def anneau(part: float, coul: str, taille: int = 74) -> str:
    """Jauge circulaire : part (0–100) d'un total."""
    r, ep = 30, 7
    c = 2 * math.pi * r
    p = max(0.0, min(100.0, part))
    return (f'<svg class="tb-ring" width="{taille}" height="{taille}" viewBox="0 0 74 74" aria-hidden="true">'
            f'<circle cx="37" cy="37" r="{r}" fill="none" stroke="#E6ECF4" stroke-width="{ep}"/>'
            f'<circle cx="37" cy="37" r="{r}" fill="none" stroke="{coul}" stroke-width="{ep}" stroke-linecap="round" '
            f'stroke-dasharray="{c * p / 100:.1f} {c:.1f}" transform="rotate(-90 37 37)"/></svg>')


def tendance(v: float | None, suffixe: str = " %") -> str:
    if v is None:
        return '<span class="tb-tend nd">—</span>'
    cls, fl = ("up", "↗") if v > 0 else (("down", "↘") if v < 0 else ("eq", "→"))
    return f'<span class="tb-tend {cls}">{fl} {"+" if v > 0 else ""}{v}{suffixe}</span>'


def gare_affluente(b: dict, G: list[str], s: str, n_suivantes: int = 5, fh: dict | None = None,
                   choisies: set | None = None) -> dict | None:
    """Gare la plus affluente du dernier lot reçu (30 min), ou de l'heure choisie (fh), dans le sens s (« E » ou « S ») :
    gare, val, part du flux (%), tend (% vs le même lot — ou la même heure — des semaines précédentes),
    autres [(gare, nb)] (les gares choisies y sont ajoutées si elles n'y sont pas), pic du jour.
    None s'il n'y a aucune validation."""
    F, N = b["F"], b["N"]
    if fh:
        vals = {g: fh["val"].get(g, {}).get(s, 0.0) for g in G}
    else:
        lot = F.get("m30", {})
        vals = {g: _somme(lot, [g], s) for g in G}
    total = sum(vals.values())
    if total < 1:
        return None
    g = max(G, key=vals.get)
    if fh:
        hab = fh["hab"].get(g, {}).get(s, 0.0) * fh["frac"] if fh["a_hab"] else 0
    else:
        refs = [_somme(F.get(f"q{k}", {}), [g], s) for k in range(1, N + 1)
                if _somme(F.get(f"q{k}", {}), b["options"][TOUTES]) > 0]
        hab = median(refs) if refs else 0
    pic = "—"
    df_j = d_horaire_recent(b["cle"], minuit(b["J"]), b["t_sup"])
    if not df_j.empty:
        d = df_j[(df_j["gare"] == g) & (df_j["sens"] == s)]
        if not d.empty:
            pic = f'{int(d.groupby("heure")["nb"].sum().idxmax()):02d}h00'
    ordre = sorted((x for x in G if x != g), key=vals.get, reverse=True)
    suivantes = [x for x in ordre[:n_suivantes] if vals[x] > 0]
    suivantes += [x for x in ordre[n_suivantes:] if x in (choisies or set())]
    autres = [(x, vals[x], ordre.index(x) + 2) for x in suivantes]
    return dict(gare=g, val=vals[g], part=vals[g] / total * 100, tend=pct(vals[g], hab) if hab else None, autres=autres, pic=pic)


def html_hero(b: dict, G: list[str], perimetre: str, fh: dict | None = None) -> str:
    """Gares les plus affluentes sur le dernier lot reçu (30 min), ou sur l'heure choisie : un classement en entrée,
    un en sortie. Tout le réseau est classé ; les gares du périmètre sont mises en évidence et chaque gare est
    cliquable (filtre « Gare »). Tendance = même lot (ou même heure), les mêmes jours des semaines précédentes."""
    N, tous = b["N"], b["options"][TOUTES]
    choisies = set(G) if perimetre != TOUTES else set()

    def etat(g: str) -> str:
        return " tb-sel" if g in choisies else (" tb-pale" if choisies else "")

    def aide(g: str) -> str:
        return f"Retirer le filtre sur {g}" if g in choisies and len(choisies) == 1 else f"Filtrer la page sur {g}"

    def carte(s: str) -> str:
        entree = s == "E"
        coul, pill = ("#168C68", "entree") if entree else ("#287BC1", "sortie")
        titre = "TOP ENTRÉES" if entree else "TOP SORTIES"
        x = gare_affluente(b, tous, s, 5, fh, choisies)
        if x is None:
            vide = ("Aucune prévision des sorties pour cette heure" if fh and fh["statut"] == "prevu" and not entree
                    else "Aucune validation " + ("pour cette heure" if fh else "dans le dernier lot"))
            return (f'<div class="tb-aff-c"><div class="tb-aff-ch"><span class="tb-aff-pill {pill}">{ICO[pill]}{titre}</span></div>'
                    f'<div class="tb-aff-vide">{vide}</div></div>')
        g, part = x["gare"], x["part"]
        suivantes = ('<div class="tb-aff-s">' + "".join(
            f'<div class="tb-cliq{etat(n)}" data-clic="gare:{esc(n)}" aria-label="{esc(aide(n))}">'
            f'<span class="r">{r}</span><span class="nm" title="{esc(n)}">{esc(n)}</span>'
            f'<span class="tb-barre"><span style="width:{v / x["val"] * 100:.0f}%;background:{coul}"></span></span>'
            f'<b>{nb(v)}</b></div>' for n, v, r in x["autres"]) + "</div>") if x["autres"] else ""
        ref = "même heure" if fh else "même lot de 30 min"
        return f"""
<div class="tb-aff-c">
  <div class="tb-aff-ch"><span class="tb-aff-pill {pill}">{ICO[pill]}{titre}</span>
    <span title="vs. {ref}, les mêmes jours des {N} semaines précédentes">{tendance(x["tend"])}</span></div>
  <div class="tb-aff-b tb-cliq{etat(g)}" data-clic="gare:{esc(g)}" aria-label="{esc(aide(g))}">
    <div><div class="tb-aff-n">{ICO["epingle"]}<span>{esc(g)}</span></div>
      <div class="tb-aff-v" style="color:{coul if not entree else '#0B1F55'}">{nb(x["val"])}<small>voyageurs<br>{"entrants" if entree else "sortants"}</small></div></div>
    <div class="tb-aff-r">{anneau(part, ROUGE if entree else coul)}<span><b>{round(part)} %</b><small>du flux<br>{"entrant" if entree else "sortant"}</small></span></div>
  </div>
  {suivantes}
  <div class="tb-aff-f">{ICO["horloge"]}Pic du jour : <b>{x["pic"]}</b></div>
</div>"""

    quand = (f"{lib_heure(fh)}" if fh else "dernier lot reçu (30 min)")
    note = (f"Heure choisie : {lib_heure(fh)} · {'prévisions du modèle' if fh['statut'] == 'prevu' else 'validations reçues'}"
            if fh else f"Validations reçues par lots de 30 minutes · dernier lot jusqu'à {hh(b['t_ref'])}")
    return f"""
<div class="tb-aff">
  {_img_tag("train_illustration.png", "tb-aff-deco")}
  <div class="tb-aff-h"><span class="ic">{ICO["train"]}</span>
    <div><b>GARES LES PLUS AFFLUENTES</b><span>Entrées / Sorties — {quand}</span></div></div>
  <div class="tb-aff-g">{carte("E")}{carte("S")}</div>
  <div class="tb-aff-note">{ICO["info"]}{note} · cliquez sur une gare pour filtrer la page</div>
</div>"""


# — Événement : analyses « à date » —
ALIGN_N1 = timedelta(days=364)  # même jour de semaine un an plus tôt
JOURS_LONG = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]


def jour_court(j: date) -> str:
    """« mer. 14/01 »"""
    return f"{JOURS[j.weekday()].lower()} {j:%d/%m}"


def evt_analyse(b: dict, G: list[str], e: Evenement) -> dict:
    """Toutes les analyses de l'événement e sur le périmètre G, comparées « à date » (jusqu'à la dernière validation reçue).

    réel       validations reçues (jours terminés + aujourd'hui jusqu'à la dernière validation)
    normal     même jour de semaine, médiane des N semaines avant l'événement (jours avec données)
    un an      même jour de semaine un an plus tôt (364 jours), arrêté à la même heure aujourd'hui
    prévu      prévisions du pipeline (effet de l'événement compris, mesuré chaque jour), à défaut la normale
    """
    cle, J, N, t_ref = b["cle"], b["J"], b["N"], b["t_ref"]
    d0, d1, un = e.debut, e.fin, timedelta(days=1)
    jours = e.jours()
    ref0 = d0 - timedelta(days=7 * N)
    contexte = [d0 - timedelta(days=i) for i in range(14, 0, -1)]
    fin_reel = min(J, d1 + un)
    h0 = t_ref.replace(minute=0, second=0, microsecond=0)
    frac = (t_ref - h0).total_seconds() / 3600
    en_cours = d0 <= J <= d1
    tous = b["options"][TOUTES]

    jr = d_journalier(cle, minuit(min(ref0, contexte[0])), minuit(max(fin_reel, d0)))
    j_n1 = d_journalier(cle, minuit(contexte[0] - ALIGN_N1), minuit(d1 + un - ALIGN_N1))
    h_norm = d_horaire_historique(cle, minuit(ref0), minuit(d0))
    h_evt = ((d_horaire_historique if J > d1 + un else d_horaire_recent)(cle, minuit(d0), min(b["t_sup"], minuit(d1 + un)))
             if J >= d0 else _vide_h())
    h_n1 = d_horaire_historique(cle, minuit(J - ALIGN_N1), minuit(J - ALIGN_N1 + un)) if en_cours else _vide_h()
    P_e, P_s = previsions_par_heure(b, G, "E"), previsions_par_heure(b, G, "S")

    jours_ok_norm = set(_par_jour(jr[(jr["jour"] >= ref0) & (jr["jour"] < d0)] if not jr.empty else jr, tous, "ES"))
    jours_h_norm = set(h_norm["jour"]) if not h_norm.empty else set()

    def par_sens(s: str) -> dict:
        reel = _par_jour(jr, G, s)
        n1 = _par_jour(j_n1, G, s)
        # Normale = MÉDIANE du même jour de semaine sur les semaines de référence : un jour anormal
        # (panne, fichier incomplet) ne la tire pas vers le bas
        normal = {j: _normale(reel, jours_ok_norm, j.weekday()) for j in jours}
        # profil horaire « normal » du jour de semaine (pour arrêter la comparaison à la même heure)
        hn: dict = {}
        if not h_norm.empty:
            d = h_norm[h_norm["gare"].isin(list(G)) & (h_norm["sens"] == s)]
            hn = {(j, int(h)): float(v) for (j, h), v in d.groupby(["jour", "heure"])["nb"].sum().items()}
        jours_h_js = {js: [j for j in jours_h_norm if j.weekday() == js] for js in range(7)}
        prof = lambda js, h: median([hn.get((j, h), 0.0) for j in jours_h_js[js]]) if jours_h_js[js] else 0.0
        aujourd_hui = _somme(b["F"].get("jour", {}), G, s)
        norm_partiel = (sum(prof(J.weekday(), h) for h in range(h0.hour)) + prof(J.weekday(), h0.hour) * frac) if en_cours else 0.0
        n1_partiel = 0.0
        if en_cours and not h_n1.empty:
            d = h_n1[h_n1["gare"].isin(list(G)) & (h_n1["sens"] == s)]
            hs = d.groupby("heure")["nb"].sum()
            n1_partiel = float(hs[hs.index < h0.hour].sum() + hs.get(h0.hour, 0.0) * frac)
        Ps = P_e if s == "E" else P_s
        prev_j: dict = {}
        for t_, (v, _, _) in Ps.items():
            prev_j[t_.date()] = prev_j.get(t_.date(), 0.0) + v
        repli = False
        valeurs, statut_j = [], []
        for j in jours:
            if j < J:
                valeurs.append(reel.get(j, 0.0)); statut_j.append("reel")
            elif j == J:
                reste = sum(v for t_, (v, _, _) in Ps.items() if t_.date() == J and t_ > h0) + Ps.get(h0, (0.0,))[0] * (1 - frac)
                if any(t_.date() == J for t_ in Ps):
                    valeurs.append(aujourd_hui + reste)
                else:
                    repli = True
                    valeurs.append(max(aujourd_hui, normal[j]))
                statut_j.append("jour")
            else:
                if j in prev_j:
                    valeurs.append(prev_j[j])
                else:
                    repli = True
                    valeurs.append(normal[j])
                statut_j.append("prevu")
        faits = [j for j in jours if j < J]
        R = sum(reel.get(j, 0.0) for j in faits) + (aujourd_hui if en_cours else 0.0)
        Nn = sum(normal[j] for j in faits) + norm_partiel
        A = sum(n1.get(j - ALIGN_N1, 0.0) for j in faits) + n1_partiel
        a_n1 = sum(n1.values()) > 0
        a_normal = sum(normal.values()) > 0
        return dict(reel=reel, n1=n1, normal=normal, valeurs=valeurs, statut=statut_j, R=R, N=Nn, A=A,
                    a_n1=a_n1, a_normal=a_normal, repli=repli, projection=sum(valeurs),
                    normal_total=sum(normal.values()), vs_normal=pct(R, Nn) if (Nn and R) else None,
                    vs_n1=pct(R, A) if (A and R and a_n1) else None, ecart_n1=(R - A) if (a_n1 and R) else None,
                    aujourd_hui=aujourd_hui, norm_partiel=norm_partiel, n1_partiel=n1_partiel)

    E, S = par_sens("E"), par_sens("S")

    # Pics horaires pendant l'événement, et profil horaire de l'événement vs normal (entrées + sorties)
    def profil_horaire(df: pd.DataFrame, sens: str) -> dict:
        if df.empty:
            return {}
        d = df[df["gare"].isin(list(G)) & df["sens"].isin(list(sens))]
        n_j = max(len(set(d["jour"])), 1)
        return {int(h): float(v) / n_j for h, v in d.groupby("heure")["nb"].sum().items()}

    pics_h = {}
    for s in "ES":
        p = profil_horaire(h_evt, s)
        if p:
            h = max(p, key=p.get)
            pics_h[s] = (h, p[h] / (sum(p.values()) or 1) * 100)
    prof_evt, prof_norm = profil_horaire(h_evt, "ES"), profil_horaire(h_norm, "ES")

    # Gares (tout le réseau, pour pouvoir en choisir une) : hausse des entrées pendant l'événement vs normal (jours terminés)
    hausses = []
    faits = [j for j in jours if j < J]
    for g in tous:
        rg = _par_jour(jr, [g], "E")
        ng = sum(_normale(rg, jours_ok_norm, j.weekday()) for j in faits)
        vg = sum(rg.get(j, 0.0) for j in faits)
        if ng > 0 and vg > 0:
            hausses.append((g, pct(vg, ng), vg - ng))
    hausses.sort(key=lambda x: -x[1])

    # Ratios quotidiens réel / normal (petites courbes entrées et sorties)
    ratios = {s: [(X["reel"].get(j, 0.0) / X["normal"][j] if X["normal"][j] else None) for j in faits]
              for s, X in (("E", E), ("S", S))}
    return dict(e=e, G=G, jours=jours, contexte=contexte, J=J, nr=len(faits), en_cours=en_cours, E=E, S=S, pics=pics_h,
                prof_evt=prof_evt, prof_norm=prof_norm, hausses=hausses, ratios=ratios, annee_n1=(d0 - ALIGN_N1).year,
                reel_contexte={s: _par_jour(jr, G, s) for s in "ES"}, h0=h0,
                # données gardées pour le filtre « Jour » (evt_jour)
                _jr=jr, _hn=h_norm, _he=h_evt, _jok=jours_ok_norm, _jhn=jours_h_norm, _frac=frac, _tous=tous, _P={"E": P_e, "S": P_s})


def _normale(par_jour: dict, jours_ref: set, jour_semaine: int) -> float:
    """Médiane des valeurs d'un jour de la semaine sur les jours de référence (0 si aucun)."""
    vals = [par_jour.get(j, 0.0) for j in jours_ref if j.weekday() == jour_semaine]
    return median(vals) if vals else 0.0


def _vide_h() -> pd.DataFrame:
    return pd.DataFrame(columns=["jour", "heure", "gare", "sens", "nb"])


def _prev_gares(b: dict, debut: datetime, fin: datetime, sens: str = "E") -> dict:
    """Prévisions par gare sur [debut, fin[ (somme des heures)."""
    df = d_previsions(b["cle"], *plage_previsions(b["J"]))
    if df.empty:
        return {}
    m = (df["date_heure"] >= debut) & (df["date_heure"] < fin) & (df["sens"] == sens)
    return {g: float(v) for g, v in df[m].groupby("gare")["nb"].sum().items()}


def evt_jour(b: dict, a: dict, d: date) -> dict:
    """Chiffres d'un seul jour de l'événement (filtre « Jour »), sur le périmètre de l'analyse.
    Jour passé : réel. Aujourd'hui : réel jusqu'à la dernière validation, puis prévisions. Jour à venir : prévisions."""
    J, G, i = a["J"], a["G"], a["jours"].index(d)
    statut = "reel" if d < J else ("jour" if d == J else "prevu")
    h0, frac, js = a["h0"], a["_frac"], d.weekday()

    # Heures du jour d : réel (heures passées), puis prévisions
    reel_h: dict = {}
    he = a["_he"]
    if not he.empty:
        dd = he[(he["jour"] == d) & he["gare"].isin(list(G))]
        for (h, s), v in dd.groupby(["heure", "sens"])["nb"].sum().items():
            reel_h.setdefault(int(h), {"E": 0.0, "S": 0.0})[s] += float(v)

    def valeur_h(h: int, s: str):
        """(valeur, prévue ?) pendant l'heure h ; None si ni réel ni prévision."""
        t = minuit(d) + timedelta(hours=h)
        r = reel_h.get(h, {}).get(s, 0.0)
        if statut == "reel" or (statut == "jour" and t < h0):
            return r, False
        p = a["_P"][s].get(t)
        if statut == "jour" and t == h0:
            return r + (p[0] * (1 - frac) if p else 0.0), True
        return (p[0] if p else None), True

    o, f = horaires(d)
    HE = [h for h in heures_affichees() if o <= h < f]
    prof = {h: valeur_h(h, "E")[0] for h in HE}
    prof_s = {h: valeur_h(h, "S")[0] for h in HE}
    prof_es = {h: (prof[h] or 0.0) + (prof_s[h] or 0.0) if prof[h] is not None or prof_s[h] is not None else None for h in HE}
    prevu_h = {h: valeur_h(h, "E")[1] for h in HE}

    # Normale horaire du jour de semaine (médiane des jours de référence), entrées + sorties
    hn, jours_js = a["_hn"], [j for j in a["_jhn"] if j.weekday() == js]
    norm_h: dict = {}
    if not hn.empty and jours_js:
        dd = hn[hn["gare"].isin(list(G))]
        tab = {(j, int(h)): float(v) for (j, h), v in dd.groupby(["jour", "heure"])["nb"].sum().items()}
        norm_h = {h: median([tab.get((j, h), 0.0) for j in jours_js]) for h in HE}

    def pic(s: str):
        v = {h: valeur_h(h, s)[0] for h in HE}
        v = {h: x for h, x in v.items() if x}
        if not v:
            return None
        h = max(v, key=v.get)
        return h, v[h] / sum(v.values()) * 100

    def chiffres(s: str) -> dict:
        X = a[s]
        if statut == "jour":
            val, ref, n1 = X["aujourd_hui"], X["norm_partiel"], X["n1_partiel"]
        else:
            val, ref, n1 = X["valeurs"][i], X["normal"][d], X["n1"].get(d - ALIGN_N1, 0.0)
        estime, normal_j = X["valeurs"][i], X["normal"][d]
        return dict(val=val, ref=ref, n1=n1, vs_normal=pct(val, ref) if (val and ref) else None,
                    vs_n1=pct(val, n1) if (val and n1) else None, ecart_n1=(val - n1) if n1 else None,
                    effet=(estime - normal_j) if normal_j else None, effet_pct=pct(estime, normal_j) if normal_j else None)

    # Gares (tout le réseau) : hausse des entrées ce jour-là vs un même jour de semaine normal
    tous, jr, jok = a["_tous"], a["_jr"], a["_jok"]
    if statut == "reel":
        par_g = {g: _par_jour(jr, [g], "E").get(d, 0.0) for g in tous}
    else:
        debut = h0 + timedelta(hours=1) if statut == "jour" else minuit(d)
        prev = _prev_gares(b, debut, minuit(d + timedelta(days=1)))
        cour = _prev_gares(b, h0, h0 + timedelta(hours=1)) if statut == "jour" else {}
        par_g = {g: prev.get(g, 0.0) + cour.get(g, 0.0) * (1 - frac)
                 + (_somme(b["F"].get("jour", {}), [g], "E") if statut == "jour" else 0.0) for g in tous}
    hausses = []
    for g in tous:
        ng = _normale(_par_jour(jr, [g], "E"), jok, js)
        if ng > 0 and par_g.get(g, 0) > 0:
            hausses.append((g, pct(par_g[g], ng), par_g[g] - ng))
    hausses.sort(key=lambda x: -x[1])
    return dict(d=d, i=i, statut=statut, E=chiffres("E"), S=chiffres("S"), pics={s: p for s in "ES" if (p := pic(s))},
                prof=prof_es, norm=norm_h, prevu_h=prevu_h, hausses=hausses)


def evt_message(a: dict, dj: dict | None = None) -> tuple[str, str, str]:
    """Titre, phrase et couleur du message « À retenir », calculés à partir des chiffres."""
    e, E = a["e"], a["E"]
    if dj:
        x = dj["E"]
        v = x["vs_normal"]
        quand = jour_court(dj["d"])
        if v is None:
            return ("Pas encore de comparaison", f"{quand} : la période de référence ne contient pas assez de validations.", "bleu")
        titre, coul = (("Fréquentation supérieure à la normale", "vert") if v >= 5 else
                       ("Fréquentation proche de la normale", "bleu") if v > -5 else ("Fréquentation inférieure à la normale", "rouge"))
        mot = {"reel": "", "jour": " (à date)", "prevu": " (prévu)"}[dj["statut"]]
        morceaux = [f"{quand}{mot} : {'+' if v > 0 else ''}{v} % d'entrées vs un {JOURS_LONG[dj['d'].weekday()]} normal"]
        if "E" in dj["pics"]:
            h = dj["pics"]["E"][0]
            morceaux.append(f"pic des entrées à {h:02d}h–{(h + 1) % 24:02d}h")
        if dj["hausses"]:
            g, p, _ = dj["hausses"][0]
            morceaux.append(f"plus forte hausse à {g} ({'+' if p > 0 else ''}{p} %)")
        return titre, " · ".join(morceaux) + ".", coul
    v = E["vs_normal"]
    if a["J"] < e.debut:
        return ("Événement à venir", f"Début dans {(e.debut - a['J']).days} jour(s) · fréquentation prévue sur la période : "
                f"{compact(E['projection'])} voyageurs.", "bleu")
    if v is None:
        return ("Pas encore de comparaison", "La période de référence ne contient pas encore assez de validations.", "bleu")
    titre, coul = (("Fréquentation supérieure à la normale", "vert") if v >= 5 else
                   ("Fréquentation proche de la normale", "bleu") if v > -5 else ("Fréquentation inférieure à la normale", "rouge"))
    morceaux = [f"{'+' if v > 0 else ''}{v} % d'entrées vs une période normale"]
    if E["vs_n1"] is not None:
        morceaux.append(f"{'+' if E['ecart_n1'] >= 0 else '−'}{nb(abs(E['ecart_n1']))} voyageurs vs {a['annee_n1']}")
    if "E" in a["pics"]:
        h = a["pics"]["E"][0]
        morceaux.append(f"pic des entrées à {h:02d}h–{(h + 1) % 24:02d}h")
    if a["hausses"]:
        g, p, _ = a["hausses"][0]
        morceaux.append(f"plus forte hausse à {g} ({'+' if p > 0 else ''}{p} %)")
    return titre, " · ".join(morceaux) + ".", coul


def svg_cumul(a: dict, W: int = 560, H: int = 190, points: bool = True, valeur_jour: bool = False) -> str:
    """Fréquentation cumulée (entrées) : l'événement (réel puis prévu en pointillés), période normale, un an plus tôt.
    valeur_jour : écrit en clair le cumul à aujourd'hui (écran TV, où l'on ne survole pas)."""
    e, E, jours, J = a["e"], a["E"], a["jours"], a["J"]
    n, nr = len(jours), a["nr"]

    def cumuler(v):
        out, s = [], 0.0
        for x in v:
            s += x
            out.append(s)
        return out

    cj = cumuler(E["valeurs"])
    cn = cumuler([E["normal"][j] for j in jours]) if E["a_normal"] else None
    c1 = cumuler([E["n1"].get(j - ALIGN_N1, 0.0) for j in jours]) if E["a_n1"] else None
    g0, d0, t0, b0 = 46, 58, 14, 24
    pas = graduation(max(cj[-1], cn[-1] if cn else 0, c1[-1] if c1 else 0, e.objectif) * 1.06)
    ymax = pas * 4
    X = lambda i: g0 + i * (W - g0 - d0) / max(n - 1, 1)
    Y = lambda v: t0 + (1 - v / ymax) * (H - t0 - b0)
    chemin = lambda vs, i0=0: "M" + " L".join(f"{X(i0 + i):.1f},{Y(v):.1f}" for i, v in enumerate(vs))
    svg = "".join(f'<line x1="{g0}" x2="{W - d0}" y1="{Y(i * pas):.1f}" y2="{Y(i * pas):.1f}" stroke="#E9EFF7"/>'
                  f'<text x="{g0 - 7}" y="{Y(i * pas) + 4:.1f}" text-anchor="end">{compact(i * pas) if i else "0"}</text>' for i in range(5))
    svg += "".join(f'<text x="{X(i):.1f}" y="{H - 6}" text-anchor="middle">{jours[i]:%d/%m}</text>'
                   for i in sorted({0, min(4, n - 1), min(9, n - 1), n - 1}))
    if e.objectif:
        yo = Y(e.objectif)
        svg += (f'<line x1="{g0}" x2="{W - d0}" y1="{yo:.1f}" y2="{yo:.1f}" stroke="#C99A2E" stroke-dasharray="3 3"/>'
                f'<text x="{g0 + 4}" y="{yo - 4:.1f}" fill="#9A6F12" font-weight="700">Objectif</text>')
    if c1:
        svg += f'<path d="{chemin(c1)}" fill="none" stroke="#9AABC6" stroke-width="2" stroke-dasharray="5 4"/>'
        svg += "".join(f'<circle cx="{X(i):.1f}" cy="{Y(v):.1f}" r="2.4" fill="#9AABC6"/>' for i, v in enumerate(c1) if points and i % 2 == 0)
    if cn:
        svg += f'<path d="{chemin(cn)}" fill="none" stroke="#1B6EF3" stroke-width="2.2"/>'
        svg += "".join(f'<circle cx="{X(i):.1f}" cy="{Y(v):.1f}" r="2.6" fill="#1B6EF3"/>' for i, v in enumerate(cn) if points and i % 2 == 0)
    if nr:
        svg += f'<path d="{chemin(cj[:nr])}" fill="none" stroke="{ROUGE}" stroke-width="3" stroke-linejoin="round"/>'
    if nr < n:
        i0 = max(nr - 1, 0)
        svg += f'<path d="{chemin(cj[i0:], i0)}" fill="none" stroke="{ROUGE}" stroke-width="3" stroke-dasharray="6 4" stroke-linejoin="round"/>'
    svg += "".join(f'<circle cx="{X(i):.1f}" cy="{Y(v):.1f}" r="{3.2 if i < nr else 2.6}" fill="{ROUGE if i < nr else "#fff"}" '
                   f'stroke="{ROUGE}" stroke-width="1.6"/>' for i, v in enumerate(cj) if points and (i < nr or i == n - 1))
    if a["en_cours"]:
        xa = X((J - e.debut).days)
        svg += (f'<line x1="{xa:.1f}" x2="{xa:.1f}" y1="{t0}" y2="{H - b0}" stroke="{ROUGE}" stroke-dasharray="3 3"/>'
                f'<rect x="{xa - 34:.1f}" y="{t0 - 2}" width="68" height="16" rx="4" fill="{ROUGE}"/>'
                f'<text x="{xa:.1f}" y="{t0 + 9.5}" text-anchor="middle" fill="#fff" font-weight="700" font-size="10">Aujourd\'hui</text>')
    if valeur_jour and nr:
        xv, yv = X(nr - 1), Y(cj[nr - 1])
        txt = compact(cj[nr - 1])
        lw = len(txt) * 7 + 14
        svg += (f'<rect x="{xv - lw / 2:.1f}" y="{yv - 30:.1f}" width="{lw:.0f}" height="20" rx="5" fill="{ROUGE}"/>'
                f'<text x="{xv:.1f}" y="{yv - 16:.1f}" text-anchor="middle" fill="#fff" font-weight="600" font-size="12">{txt}</text>')
    fins = sorted([(Y(cj[-1]), ROUGE, cj[-1])] + ([(Y(cn[-1]), "#1B6EF3", cn[-1])] if cn else [])
                  + ([(Y(c1[-1]), "#7F93B3", c1[-1])] if c1 else []))
    ys: list[float] = []
    for y, _, _ in fins:
        ys.append(max(y, ys[-1] + 14) if ys else y)
    svg += "".join(f'<text x="{W - d0 + 8}" y="{yy + 4:.1f}" fill="{c}" font-weight="800" font-size="12">{compact(v)}</text>'
                   for yy, (_, c, v) in zip(ys, fins))
    for i, j in enumerate(jours):
        svg += survol(X(i), (W - g0 - d0) / max(n - 1, 1) / 2, t0, H - b0, W, f"{JOURS_C[j.weekday()]} {j:%d/%m} · cumul", [
            (ROUGE, e.court + (" (réel)" if i < nr else " (prévu)"), nb(cj[i])),
            ("#1B6EF3", "Normale", nb(cn[i]) if cn else None),
            ("#9AABC6", "Un an plus tôt", nb(c1[i]) if c1 else None)])
    return (f'<svg class="tb-svg" viewBox="0 0 {W} {H}" font-size="10.5" fill="#4A5F86" '
            f'font-family="Plus Jakarta Sans, sans-serif" role="img" aria-label="Fréquentation cumulée pendant l’événement">{svg}</svg>')


def legende_cumul(a: dict) -> str:
    E = a["E"]
    prevu = "" if a["nr"] == len(a["jours"]) else (" <em>(prévu en pointillés)</em>" if not E["repli"]
                                                  else " <em>(prévu : prévisions, complétées par la moyenne normale)</em>")
    return (f'<div class="tb-jl"><span><i style="background:{ROUGE}"></i>{esc(a["e"].court)}{prevu}</span>'
            + ('<span><i style="background:#1B6EF3"></i>Période normale</span>' if E["a_normal"] else "")
            + (f'<span><i style="background:#9AABC6"></i>Même période {a["annee_n1"]}</span>' if E["a_n1"] else "") + "</div>")


def html_evt_resume(b: dict, G: list[str], perimetre: str, e: Evenement) -> str:
    """Résumé de l'événement sur la page Fréquentation : 3 indicateurs, courbe cumulée, message « À retenir »
    et lien vers l'onglet de l'événement (bloc cliquable : « nav:evenement »)."""
    a = evt_analyse(b, G, e)
    E = a["E"]
    titre, phrase, coul = evt_message(a)
    if a["J"] < e.debut:
        k1 = f'<b>{nb(E["projection"])}</b><span class="lib">voyageurs prévus sur la période</span>'
    else:
        k1 = (f'<div class="tb-jr-kv"><b>{nb(E["R"])}</b>{"<i></i>" + tendance(E["vs_normal"]) if E["vs_normal"] is not None else ""}</div>'
              f'<span class="lib">voyageurs depuis le début{" · vs. normal, à date" if E["vs_normal"] is not None else ""}</span>')
    if E["ecart_n1"] is not None:
        # Le pourcentage manque quand l'an dernier, à la même heure, il n'y avait encore aucune validation (premier
        # jour d'un événement, tôt le matin, ou jour sans service) : l'écart en voyageurs reste juste, sans « % ».
        pct_n1 = f' ({"+" if E["vs_n1"] > 0 else ""}{E["vs_n1"]} %)' if E["vs_n1"] is not None else ""
        k2 = (f'<b>{"+" if E["ecart_n1"] >= 0 else "−"}{nb(abs(E["ecart_n1"]))}</b>'
              f'<span class="lib">voyageurs {"supplémentaires" if E["ecart_n1"] >= 0 else "en moins"} vs {a["annee_n1"]}'
              f'{pct_n1}</span>')
    else:
        k2 = '<b>—</b><span class="lib">comparaison avec l’an dernier indisponible</span>'
    if e.objectif:
        atteint = round(E["R"] / e.objectif * 100)
        k3 = (f'<b>{compact(e.objectif)}</b><span class="lib">objectif cumulé · {atteint} % atteint, '
              f'{compact(E["projection"])} projetés</span>')
    else:
        vs = pct(E["projection"], E["normal_total"]) if E["normal_total"] else None
        k3 = (f'<b>{compact(E["projection"])}</b><span class="lib">projection fin de l’événement'
              f'{f" ({chr(43) if vs > 0 else chr(8722)}{abs(vs)} % vs normal)" if vs is not None else ""}</span>')
    emb = f'<img class="tb-jr-emb" src="{e.embleme}" alt="">' if e.embleme else ""
    return f"""
<div class="tb-card tb-jr">
  <div class="tb-jr-h">
    <span class="tb-jr-tag">{esc(e.libelle.upper())}</span><i class="sep"></i>
    <div class="tb-jr-t">Impact sur la fréquentation du TER<span>{statut_evt(e, a["J"])} · {e.debut:%d/%m} → {e.fin:%d/%m/%Y} · entrées · {esc(cible_txt(perimetre, G))}</span></div>
    {emb}
  </div>
  <div class="tb-jr-k">
    <div class="k rose"><span class="ic">{ICO["groupe"]}</span><div>{k1}</div></div>
    <div class="k"><span class="ic rond">{ICO["plus"]}</span><div>{k2}</div></div>
    <div class="k"><span class="ic">{ICO[e.icone]}</span><div>{k3}</div></div>
  </div>
  <div class="tb-jr-c"><div class="tb-jr-ct">{ICO["courbe"]}Évolution cumulée de la fréquentation</div>
    {svg_cumul(a)}{legende_cumul(a)}</div>
  <div class="tb-jr-m {coul}">{ICO["barres"]}<b>{titre}</b><i></i><span>{esc(phrase)}</span>
    <a data-clic="nav:evenement" role="link">Voir le détail →</a></div>
</div>"""


# — Page de l'événement (détail) —
def svg_quotidien(a: dict, jour: date | None = None, W: int = 760, H: int = 250) -> str:
    """Entrées par jour : 2 semaines avant l'événement puis toute la période (bande rose).
    Chaque jour de la bande est cliquable (filtre « Jour ») ; le jour choisi est encadré."""
    e, E = a["e"], a["E"]
    jours = a["contexte"] + a["jours"]
    n, J = len(jours), a["J"]
    v26 = [a["reel_contexte"]["E"].get(j) for j in a["contexte"]] + [
        (E["valeurs"][i] if s == "reel" else None) for i, s in enumerate(E["statut"])]
    # prévu (aujourd'hui compris, journée pas finie), relié au dernier jour réel
    prev = [None] * len(a["contexte"]) + [(E["valeurs"][i] if s != "reel" or (i + 1 < len(E["statut"]) and E["statut"][i + 1] != "reel")
                                           else None) for i, s in enumerate(E["statut"])]
    vn1 = [E["n1"].get(j - ALIGN_N1) for j in jours] if E["a_n1"] else [None] * n
    vn = [None] * len(a["contexte"]) + [E["normal"][j] for j in a["jours"]] if E["a_normal"] else [None] * n
    vals = [x for s in (v26, prev, vn1, vn) for x in s if x]
    pas = graduation(max(vals + [1]) * 1.1)
    ymax = pas * 4
    g0, d0, t0, b0 = 48, 14, 26, 26
    larg = (W - g0 - d0) / n
    X = lambda i: g0 + (i + .5) * larg
    Y = lambda v: t0 + (1 - v / ymax) * (H - t0 - b0)

    def courbe(s, coul, ep=2.4, tiret=""):
        segs, cur = [], []
        for i, v in enumerate(s):
            if v is None:
                if len(cur) > 1:
                    segs.append(cur)
                cur = []
            else:
                cur.append((X(i), Y(v)))
        if len(cur) > 1:
            segs.append(cur)
        return "".join(f'<path d="M{" L".join(f"{x:.1f},{y:.1f}" for x, y in sg)}" fill="none" stroke="{coul}" '
                       f'stroke-width="{ep}" stroke-linejoin="round"{tiret}/>' for sg in segs)

    i0 = len(a["contexte"])
    x0, x1 = X(i0) - larg / 2, X(n - 1) + larg / 2
    lib = f"{e.court} ({e.debut:%d/%m} → {e.fin:%d/%m})"
    lw = len(lib) * 6.3 + 20
    etiquette = (f'<rect x="{x0 + 6:.1f}" y="{t0 + 6}" width="{lw:.0f}" height="18" rx="5" fill="#fff" stroke="#F3C3CF"/>'
                 f'<text x="{x0 + 6 + lw / 2:.1f}" y="{t0 + 18.5}" text-anchor="middle" fill="{ROUGE}" font-weight="700">{esc(lib)}</text>')
    svg = f'<rect x="{x0:.1f}" y="{t0}" width="{x1 - x0:.1f}" height="{H - t0 - b0}" fill="#FBE7EC" opacity=".75"/>'
    if jour in jours:
        k = jours.index(jour)
        svg += (f'<rect x="{X(k) - larg / 2 + 1:.1f}" y="{t0}" width="{larg - 2:.1f}" height="{H - t0 - b0}" fill="none" '
                f'stroke="#0B1F55" stroke-width="2" rx="4"/>')
    svg += "".join(f'<line x1="{g0}" x2="{W - d0}" y1="{Y(i * pas):.1f}" y2="{Y(i * pas):.1f}" stroke="#E9EFF7"/>'
                   f'<text x="{g0 - 8}" y="{Y(i * pas) + 4:.1f}" text-anchor="end">{compact(i * pas) if i else "0"}</text>' for i in range(5))
    k_sel = jours.index(jour) if jour in jours else -9
    svg += "".join(f'<text x="{X(i):.1f}" y="{H - 7}" text-anchor="middle"{" font-weight=\"800\" fill=\"#7D142F\"" if i == k_sel else ""}>'
                   f'{jours[i]:%d/%m}</text>' for i in range(n) if i == k_sel or (i % 3 == 0 and abs(i - k_sel) > 1))
    svg += courbe(vn1, "#AFBDD3", 2) + courbe(vn, "#1B6EF3", 2.4) + courbe(prev, ROUGE, 2.6, ' stroke-dasharray="6 4"') + courbe(v26, ROUGE, 2.8)
    if J in jours:
        xa = X(jours.index(J))
        svg += f'<line x1="{xa:.1f}" x2="{xa:.1f}" y1="{t0}" y2="{H - b0}" stroke="{ROUGE}" stroke-dasharray="2 3"/>'
    svg += etiquette
    for i, j in enumerate(jours):
        reel_i = v26[i]
        prev_i = prev[i] if reel_i is None else None
        dans = i >= i0
        num = f" · jour {i - i0 + 1}/{e.nb_jours}" if dans else ""
        svg += survol(X(i), larg / 2, t0, H - b0, W, f"{JOURS_C[j.weekday()]} {j:%d/%m/%Y}{num}", [
            (ROUGE, "Réel" if j != J else "Aujourd’hui (en cours)", nb(reel_i) if reel_i is not None and j != J else None),
            (ROUGE, "Prévu" if j != J else "Aujourd’hui (estimé)", nb(prev_i) if prev_i is not None else None),
            ("#1B6EF3", "Normale", nb(vn[i]) if vn[i] is not None else None),
            ("#AFBDD3", "Un an plus tôt", nb(vn1[i]) if vn1[i] is not None else None)],
            clic=f"jour:{j.isoformat()}" if dans else "",
            aide=(f"Retirer le filtre sur le {jour_court(j)}" if j == jour else f"Filtrer la page sur le {jour_court(j)}") if dans else "")
    return (f'<svg class="tb-svg" viewBox="0 0 {W} {H}" font-size="10.5" fill="#4A5F86" '
            f'font-family="Plus Jakarta Sans, sans-serif" role="img" aria-label="Entrées par jour">{svg}</svg>')


def svg_profil(prof: dict, norm: dict, lib: str, portee: str, prevu_h: dict | None = None, W: int = 380, H: int = 210) -> str:
    """Profil horaire (entrées + sorties) : l'événement (jour moyen ou jour choisi) vs normal.
    prevu_h : {heure : True} pour les heures prévues (tracées en pointillés)."""
    HE = heures_affichees()
    pj = [prof.get(h) for h in HE]
    pn = [norm.get(h, 0.0) for h in HE]
    pas = graduation(max([x for x in pj if x] + pn + [1]) * 1.1)
    ymax = pas * 4
    g0, d0, t0, b0 = 40, 8, 10, 24
    X = lambda i: g0 + i * (W - g0 - d0) / max(len(HE) - 1, 1)
    Y = lambda v: t0 + (1 - v / ymax) * (H - t0 - b0)
    trace = lambda pts: "M" + " L".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in pts)
    svg = "".join(f'<line x1="{g0}" x2="{W - d0}" y1="{Y(i * pas):.1f}" y2="{Y(i * pas):.1f}" stroke="#E9EFF7"/>'
                  f'<text x="{g0 - 6}" y="{Y(i * pas) + 4:.1f}" text-anchor="end">{compact(i * pas) if i else "0"}</text>' for i in range(5))
    svg += "".join(f'<text x="{X(i):.1f}" y="{H - 6}" text-anchor="middle">{h % 24:02d}h</text>' for i, h in enumerate(HE) if h % 3 == 0)
    reel = [(i, v) for i, v in enumerate(pj) if v is not None and not (prevu_h or {}).get(HE[i])]
    futur = [(i, v) for i, v in enumerate(pj) if v is not None and (prevu_h or {}).get(HE[i])]
    if reel and futur:
        futur = [reel[-1]] + futur  # relie le prévu au dernier point réel
    tous = reel + futur[1 if reel and futur else 0:]
    if len(tous) > 1:
        aire = trace(tous) + f" L{X(tous[-1][0]):.1f},{Y(0):.1f} L{X(tous[0][0]):.1f},{Y(0):.1f} Z"
        svg += f'<path d="{aire}" fill="rgba(125,20,47,.10)"/>'
    svg += f'<path d="{trace(list(enumerate(pn)))}" fill="none" stroke="#1B6EF3" stroke-width="2.2"/>'
    if len(reel) > 1:
        svg += f'<path d="{trace(reel)}" fill="none" stroke="{ROUGE}" stroke-width="2.6" stroke-linejoin="round"/>'
    if len(futur) > 1:
        svg += f'<path d="{trace(futur)}" fill="none" stroke="{ROUGE}" stroke-width="2.4" stroke-dasharray="5 4" stroke-linejoin="round"/>'
    for i, h in enumerate(HE):
        v, p_ = pj[i], (prevu_h or {}).get(h)
        svg += survol(X(i), (W - g0 - d0) / max(len(HE) - 1, 1) / 2, t0, H - b0, W, f"{h % 24:02d}h–{(h + 1) % 24:02d}h · {portee}", [
            (ROUGE, lib + (" (prévu)" if p_ else ""), nb(v) if v is not None else "—"), ("#1B6EF3", "Normale", nb(pn[i])),
            ("#9AABC6", "Écart", f"{'+' if (v or 0) >= pn[i] else ''}{pct(v, pn[i])} %" if pn[i] and v else None)])
    return (f'<svg class="tb-svg" viewBox="0 0 {W} {H}" font-size="10" fill="#4A5F86" '
            f'font-family="Plus Jakarta Sans, sans-serif" role="img" aria-label="Profil horaire">{svg}</svg>')


def sparkline(ratios: list, coul: str, W: int = 150, H: int = 38, jours: list | None = None) -> str:
    """Mini-courbe (rapport au jour normal, 1 = normal) ; avec « jours », une infobulle par point au survol."""
    pts = [(jours[i] if jours and i < len(jours) else None, r) for i, r in enumerate(ratios) if r is not None]
    v = [r for _, r in pts]
    if len(v) < 2:
        return ""
    lo, hi = min(v + [1]) * .97, max(v + [1]) * 1.03
    X = lambda i: 2 + i * (W - 4) / (len(v) - 1)
    Y = lambda r: H - 3 - (r - lo) / ((hi - lo) or 1) * (H - 6)
    return (f'<svg class="tb-spark" viewBox="0 0 {W} {H}" aria-hidden="true">'
            f'<line x1="0" x2="{W}" y1="{Y(1):.1f}" y2="{Y(1):.1f}" stroke="#C9D6E8" stroke-dasharray="3 3"/>'
            f'<path d="M{" L".join(f"{X(i):.1f},{Y(r):.1f}" for i, r in enumerate(v))}" fill="none" stroke="{coul}" stroke-width="2.2"/>'
            + "".join(survol(X(i), (W - 4) / (len(v) - 1) / 2, 0, H, W, f"{j:%d/%m}" if j else f"Jour {i + 1}",
                             [(coul, "vs normal", f"{'+' if r >= 1 else '−'}{abs(round((r - 1) * 100))} %")]) for i, (j, r) in enumerate(pts))
            + "</svg>")


def html_evt_kpis(a: dict, dj: dict | None = None) -> str:
    e, E, S = a["e"], a["E"], a["S"]
    signe = lambda v: f'{"+" if v > 0 else ""}{v} %'
    if dj:  # un seul jour
        x, d, st_ = dj["E"], dj["d"], dj["statut"]
        quand, nom = jour_court(d), JOURS_LONG[d.weekday()]
        lib1 = {"reel": f"Entrées le {quand}", "jour": f"Entrées le {quand} <em>(à {hh(a['h0'] + timedelta(hours=a['_frac']))})</em>",
                "prevu": f"Entrées prévues le {quand}"}[st_]
        pic = dj["pics"].get("E")
        return '<div class="tb-kpis">' + "".join([
            carte_kpi("groupe", "#F6E5EA", ROUGE, lib1, f'<span style="color:{ROUGE}">{nb(x["val"])}</span>',
                      (_delta(x["vs_normal"], " %") + f'<span class="sm">vs. un {nom} normal{", à date" if st_ == "jour" else ""}</span>')
                      if x["vs_normal"] is not None else '<span class="sm">pas de référence normale</span>'),
            carte_kpi("courbe", "#D9F5EA", "#12B97A", f"Écart vs {a['annee_n1']} <em>({quand})</em>",
                      signe(x["vs_n1"]) if x["vs_n1"] is not None else "—",
                      f'<span class="sm">{"+" if x["ecart_n1"] >= 0 else "−"}{nb(abs(x["ecart_n1"]))} voyageurs</span>'
                      if x["ecart_n1"] is not None else f'<span class="sm">pas de données {a["annee_n1"]}</span>'),
            carte_kpi("horloge", "#F6E5EA", ROUGE, f"Pic de fréquentation <em>({quand})</em>",
                      f'{pic[0]:02d}h – {(pic[0] + 1) % 24:02d}h' if pic else "—",
                      f'<span class="sm">≈ {round(pic[1])} % des entrées du jour{" (réel + prévu)" if st_ != "reel" else ""}</span>'
                      if pic else '<span class="sm">pas de données</span>'),
            carte_kpi(e.icone, "#E3F0FE", "#0A66F0", f"Voyageurs en plus <em>(effet {esc(e.court)})</em>",
                      f'<span style="color:{ROUGE}">{"+" if (x["effet"] or 0) >= 0 else "−"}{nb(abs(x["effet"]))}</span>'
                      if x["effet"] is not None else "—",
                      f'<span class="sm">{signe(x["effet_pct"]) + " " if x["effet_pct"] is not None else ""}vs un {nom} normal'
                      f'{" · estimé" if st_ == "jour" else (" · prévu" if st_ == "prevu" else "")}</span>'),
        ]) + "</div>"
    tot = E["R"] + S["R"]
    pic = a["pics"].get("E")
    vs_n = E["vs_normal"]
    proj_vs = pct(E["projection"], E["normal_total"]) if E["normal_total"] else None
    termine = a["J"] > e.fin  # bilan : toutes les journées sont complètes
    a_date = "" if termine else ", à date"
    if termine and not e.objectif:
        n_j = max(len(a["jours"]), 1)
        derniere = carte_kpi("barres", "#E3F0FE", "#0A66F0", "Moyenne par jour <em>(entrées)</em>",
                             f'<span style="color:{ROUGE}">{nb(E["R"] / n_j)}</span>',
                             f'<span class="sm">sur {n_j} jour{"s" if n_j > 1 else ""}'
                             + (f' · une journée normale : {nb(E["normal_total"] / n_j)}' if E["normal_total"] else "") + "</span>")
    else:
        derniere = carte_kpi("barres", "#E3F0FE", "#0A66F0", ("Objectif" if e.objectif else "Projection fin de l’événement"),
                             f'<span style="color:{ROUGE}">{compact(e.objectif if e.objectif else E["projection"])}</span>',
                             (f'<span class="sm">{round(E["R"] / e.objectif * 100)} % atteint'
                              + ("" if termine else f' · {compact(E["projection"])} projetés') + "</span>" if e.objectif else
                              f'<span class="sm">{signe(proj_vs) + " vs normal · " if proj_vs is not None else ""}réel + prévisions</span>'))
    return '<div class="tb-kpis">' + "".join([
        carte_kpi("groupe", "#F6E5EA", ROUGE, ("Voyageurs sur toute la période" if termine else "Voyageurs depuis le début")
                  + " <em>(entrées)</em>",
                  f'<span style="color:{ROUGE}">{nb(E["R"])}</span>',
                  (_delta(vs_n, " %") + f'<span class="sm">vs. période normale{a_date}</span>') if vs_n is not None
                  else f'<span class="sm">{nb(tot)} validations entrées + sorties</span>'),
        carte_kpi("courbe", "#D9F5EA", "#12B97A", f"Écart vs {a['annee_n1']}" + ("" if termine else " <em>(à date)</em>"),
                  signe(E["vs_n1"]) if E["vs_n1"] is not None else "—",
                  f'<span class="sm">{"+" if (E["ecart_n1"] or 0) >= 0 else "−"}{nb(abs(E["ecart_n1"]))} voyageurs</span>'
                  if E["ecart_n1"] is not None else f'<span class="sm">pas de données {a["annee_n1"]}</span>'),
        carte_kpi("horloge", "#F6E5EA", ROUGE, "Pic de fréquentation <em>(entrées)</em>",
                  f'{pic[0]:02d}h – {(pic[0] + 1) % 24:02d}h' if pic else "—",
                  f'<span class="sm">≈ {round(pic[1])} % des entrées du jour, pendant l’événement</span>' if pic
                  else '<span class="sm">pas encore de données</span>'),
        derniere,
    ]) + "</div>"


def html_evt_es(a: dict, dj: dict | None = None) -> str:
    def bloc_es(s, lib, coul, fond):
        X = dj[s] if dj else a[s]
        v = X["vs_normal"]
        val = X["val"] if dj else X["R"]
        sous = (("vs normal · " if a["J"] > a["e"].fin else "vs normal, à date · ") if not dj else
                "vs normal, à date · " if dj["statut"] == "jour" else
                ("prévu, vs normal · " if dj["statut"] == "prevu" else f"vs un {JOURS_LONG[dj['d'].weekday()]} normal · "))
        return (f'<div class="tb-je" style="background:{fond}"><small>{lib}</small>'
                f'<b style="color:{coul}">{("+" if v > 0 else "") + str(v) + " %" if v is not None else "—"}</b>'
                f'<span>{sous}{nb(val)}</span>{sparkline(a["ratios"][s], coul, jours=a["jours"])}</div>')
    portee = f' <span>({jour_court(dj["d"])})</span>' if dj else ""
    return (f'<div class="tb-card tb-pad"><div class="tb-jt">{ICO["fleches"]}Entrées vs sorties{portee}</div>'
            f'<div class="tb-je-g">{bloc_es("E", "Entrées", "#12915F", "#F0FAF5")}{bloc_es("S", "Sorties", "#1B6EF3", "#F0F6FE")}</div>'
            f'<div class="tb-jn">Courbes : chaque jour de l’événement rapporté à un jour normal (pointillé = normal).</div></div>')


def html_evt_pics(a: dict, dj: dict | None = None) -> str:
    pics_ = dj["pics"] if dj else a["pics"]

    def bloc_p(s, lib, coul):
        p = pics_.get(s)
        if not p:
            return f'<div class="tb-jp"><small>{lib}</small><b>—</b></div>'
        return (f'<div class="tb-jp"><small>{lib}</small><b>{p[0]:02d}h – {(p[0] + 1) % 24:02d}h</b>'
                f'<span>≈ {round(p[1])} % du total du jour</span>'
                f'<span class="tb-barre" data-tip="{lib} · pic {p[0]:02d}h–{(p[0] + 1) % 24:02d}h · {round(p[1])} % du jour"><span style="width:{min(100, p[1] * 4):.0f}%;background:{coul}"></span></span></div>')
    portee = jour_court(dj["d"]) if dj else "jour moyen de l’événement"
    return (f'<div class="tb-card tb-pad"><div class="tb-jt">{ICO["horloge"]}Pics de fréquentation <span>({portee})</span></div>'
            f'<div class="tb-je-g">{bloc_p("E", "Entrées", "#17A97B")}{bloc_p("S", "Sorties", "#1E87FC")}</div></div>')


def html_evt_gares(a: dict, dj: dict | None, perimetre: str) -> str:
    """Top gares (hausse des entrées vs normal) : une ligne cliquable par gare (filtre « Gare »)."""
    e = a["e"]
    h = dj["hausses"] if dj else a["hausses"]
    portee = (jour_court(dj["d"]) + {"reel": "", "jour": ", estimé", "prevu": ", prévu"}[dj["statut"]]) if dj else "jours terminés"
    tete = f'<div class="tb-jt">{ICO["trophee"]}Top gares <span>(hausse des entrées vs normal · {portee})</span></div>'
    if not h:
        return (f'<div class="tb-card tb-pad">{tete}'
                '<div class="tb-vide-b">Disponible dès la fin du premier jour de l’événement.</div></div>')
    choisies = set(a["G"]) if perimetre != TOUTES else set()
    rangs = {g: k for k, (g, _, _) in enumerate(h)}
    top = h[:5] + [x for x in h[5:] if x[0] in choisies]
    mx = max(abs(p) for _, p, _ in top) or 1
    lignes = ""
    for g, p, v in top:
        sel = g in choisies
        cls = "tb-jg tb-cliq" + (" tb-sel" if sel else (" tb-pale" if choisies else ""))
        site = '<em class="site">site de l’événement</em>' if g in e.gares else ""
        aide = f"Retirer le filtre sur {g}" if sel and len(choisies) == 1 else f"Filtrer la page sur {g}"
        lignes += (f'<div class="{cls}" data-clic="gare:{esc(g)}" aria-label="{esc(aide)}" aria-pressed="{"true" if sel else "false"}">'
                   f'<span class="r">{rangs[g] + 1}.</span><span class="nm" title="{esc(g)}">{esc(g)}{site}</span>'
                   f'<b class="{"up" if p >= 0 else "down"}">{"+" if p > 0 else ""}{p} %</b>'
                   f'<span class="tb-barre" data-tip="{esc(g)} · {"+" if p > 0 else ""}{p} % vs normal · {"+" if v >= 0 else "−"}{nb(abs(v))} voyageurs">'
                   f'<span style="width:{abs(p) / mx * 100:.0f}%;background:{"#D46A86" if p >= 0 else "#9AABC6"}"></span></span>'
                   f'<small>{"+" if v >= 0 else "−"}{nb(abs(v))} voyageurs</small></div>')
    return f'<div class="tb-card tb-pad">{tete}{lignes}</div>'


def _choix_perimetre(cle_widget: str):
    """Liste « Périmètre » changée à la main : le choix devient le filtre de gare commun aux pages."""
    ss["perimetre"] = ss.get(cle_widget, TOUTES)


def perimetre_courant(opts: dict) -> str:
    """Filtre de gare commun aux pages Fréquentation et Événement (liste « Périmètre » ou clic sur une gare)."""
    p = ss.get("perimetre", TOUTES)
    if p not in opts:
        p = TOUTES
    ss["perimetre"] = p
    return p


def basculer_gare(g: str, opts: dict):
    """Clic sur une gare : filtre la page sur cette gare ; un second clic retire le filtre."""
    cible = PREFIXE_GARE + g
    if cible not in opts:  # gare inconnue du filtre (ou réseau d'une seule gare)
        cible = TOUTES
    ss["perimetre"] = TOUTES if ss.get("perimetre") == cible else cible


def puce_perimetre(perimetre: str) -> list[tuple[str, str]]:
    if perimetre == TOUTES:
        return []
    if perimetre.startswith(PREFIXE_GARE):
        return [(f"Gare : {perimetre[len(PREFIXE_GARE):]}", "retirer:gare")]
    return [(f"Périmètre : {perimetre}", "retirer:gare")]


@st.fragment(run_every=RAFRAICHISSEMENT)
def page_evenement(code: str | None = None):
    """Page d'un événement : celui mis en avant (code None), ou un autre par son code (onglet d'un événement terminé
    gardé au menu, lien de la page Comparaison). Un événement terminé se lit en bilan, sur ses journées complètes."""
    _reglages_a_jour()
    e = evenement_actif() if code is None else evt_par_code(code)
    termine = e is not None and maintenant().date() > e.fin
    titre = e.libelle if e else "Événement"
    sous = f"Bilan · événement terminé le {e.fin:%d/%m/%Y}" if termine else "Impact sur la fréquentation du TER"
    try:
        b = freq_base()
    except ErreurDonnees as err:
        md(html_entete(maintenant(), titre, sous, etat_donnees(None, erreur=True), evt=e))
        md(html_erreur(err.titre, err.detail, err.conseil))
        return
    md(html_entete(b["now"], titre, sous, etat_donnees(b), evt=e))
    if e is None and code is not None:  # événement masqué, supprimé ou trop ancien depuis l'ouverture du lien
        md(html_alerte_evenements())
        md('<div class="tb-card tb-pad"><b>Événement introuvable.</b> <span class="sm">Il n’est plus dans la table '
           'ref_evenements, ou il a plus de deux ans. La page Comparaison liste les événements disponibles.</span></div>')
        return
    if e is None:  # l'événement vient de sortir de la période d'affichage, ou la table est illisible
        md(html_alerte_evenements())
        md('<div class="tb-card tb-pad"><b>Aucun événement en cours ou proche.</b> '
           '<span class="sm">L’onglet réapparaît quelques jours avant le prochain événement de la table ref_evenements.</span></div>')
        return
    opts = b["options"]
    jours_iso = [j.isoformat() for j in e.jours()]
    for v in clics("evt"):  # clics reçus : gare (commun avec la page Fréquentation), jour
        if v.startswith("gare:"):
            basculer_gare(v[5:], opts)
        elif v.startswith("jour:"):
            ss["jour_evt"] = None if ss.get("jour_evt") == v[5:] else v[5:]
        elif v == "retirer:gare":
            ss["perimetre"] = TOUTES
        elif v == "retirer:jour":
            ss["jour_evt"] = None
        elif v == "effacer":
            ss["perimetre"], ss["jour_evt"] = TOUTES, None
    perimetre = perimetre_courant(opts)
    jour = date.fromisoformat(ss["jour_evt"]) if ss.get("jour_evt") in jours_iso else None
    with st.container(key="bloc_ctrl"):
        c1, c2 = st.columns([1.3, 2.1], vertical_alignment="center")
        ss["zone_evt"] = perimetre
        c1.selectbox("Périmètre", list(opts), key="zone_evt", label_visibility="collapsed",
                     on_change=_choix_perimetre, args=("zone_evt",))
        G = opts[perimetre]
        service = (f" · service de {e.horaires[0] % 24:02d}h à "
                   + (f"{e.fin_service - 24:02d}h le lendemain" if e.fin_service else f"{e.horaires[1] % 24:02d}h")
                   if e.horaires else "")
        portee_cmp = ("bilan sur les journées complètes" if termine else
                      f'comparaisons « à date », arrêtées à la dernière validation reçue ({hh(b["t_ref"])})')
        md(f'<div class="tb-ctrl-t">Période de l’événement : {e.debut:%d/%m} → {e.fin:%d/%m/%Y} · {statut_evt(e, b["J"])}{service} · '
           f'{portee_cmp}</div>', c2)
    puces = puce_perimetre(perimetre) + ([(f"Jour : {jour_court(jour)}", "retirer:jour")] if jour else [])
    bloc(html_filtres(puces, "Cliquez sur une gare du classement « Top gares » ou sur un jour de la bande rose du graphique : "
                             "toute la page se filtre. Cliquez à nouveau pour annuler."), "clic_evt_filtres")
    try:
        a = evt_analyse(b, G, e)
        dj = evt_jour(b, a, jour) if jour else None
    except ErreurDonnees as err:
        md(html_erreur(err.titre, err.detail, err.conseil))
        return
    md(html_evt_kpis(a, dj))
    g, d = st.columns([2.05, 1])
    portee = esc(cible_txt(perimetre, G))
    bloc(f'<div class="tb-card tb-pad"><div class="tb-ch"><div class="tb-jt">{ICO["barres"]}Évolution des validations '
         f'<span>(entrées par jour · {portee})</span></div>'
         f'<div class="tb-jl"><span><i style="background:{ROUGE}"></i>Réel</span>'
         + ("" if termine else f'<span><i style="background:{ROUGE};opacity:.45"></i>Prévu (modèle avec effet événement)</span>')
         + ('<span><i style="background:#1B6EF3"></i>Période normale</span>' if a["E"]["a_normal"] else "")
         + ('<span><i style="background:#AFBDD3"></i>Un an plus tôt</span>' if a["E"]["a_n1"] else "")
         + f'</div></div>{svg_quotidien(a, jour)}</div>', "clic_evt_quotidien", g)
    if dj:
        prof = svg_profil(dj["prof"], dj["norm"], e.court, jour_court(jour), dj["prevu_h"])
        leg = (f'<span><i style="background:{ROUGE}"></i>{esc(e.court)}, {jour_court(jour)}'
               f'{" (pointillé = prévu)" if any(dj["prevu_h"].values()) else ""}</span>'
               f'<span><i style="background:#1B6EF3"></i>Un {JOURS_LONG[jour.weekday()]} normal</span>')
        sous_p = f"{jour_court(jour)}, entrées + sorties"
    else:
        prof = svg_profil(a["prof_evt"], a["prof_norm"], e.court, "jour moyen")
        leg = (f'<span><i style="background:{ROUGE}"></i>Pendant l’événement</span>'
               f'<span><i style="background:#1B6EF3"></i>Période normale</span>')
        sous_p = "jour moyen, entrées + sorties"
    md(f'<div class="tb-card tb-pad"><div class="tb-jt">{ICO["horloge"]}Profil horaire <span>({sous_p})</span></div>'
       f'{prof}<div class="tb-jl">{leg}</div></div>', d)
    c1, c2, c3 = st.columns(3)
    md(html_evt_es(a, dj), c1)
    md(html_evt_pics(a, dj), c2)
    bloc(html_evt_gares(a, dj, perimetre), "clic_evt_gares", c3)
    titre_m, phrase, coul = evt_message(a, dj)
    md(f'<div class="tb-jr-m {coul} seul">{ICO["ampoule"]}<b>À retenir</b><i></i><span>{esc(titre_m)} : {esc(phrase)}</span></div>')
    md('<div class="tb-jn">Période normale : même jour de la semaine, médiane des '
       f'{b["N"]} semaines avant l’événement. Un an plus tôt : même jour de la semaine, 364 jours avant. '
       + ('Événement terminé : bilan sur les journées complètes.</div>' if termine else
          'Prévu : prévisions du pipeline, qui appliquent l’effet de l’événement mesuré chaque jour. '
          'Toutes les comparaisons s\'arrêtent à la même heure que la dernière validation reçue.</div>'))


def pics(vals: list[float], seuil: float = .45, ecart: int = 4, maxi: int = 4) -> list[int]:
    """Indices des pics locaux significatifs, espacés d'au moins « ecart » points."""
    m = max(vals, default=0) or 1
    cand = [i for i in range(1, len(vals) - 1) if vals[i] >= vals[i - 1] and vals[i] > vals[i + 1] and vals[i] >= seuil * m]
    garde: list[int] = []
    for i in sorted(cand, key=lambda i: -vals[i]):
        if all(abs(i - j) >= ecart for j in garde):
            garde.append(i)
    return sorted(garde[:maxi])


def html_prevision(b: dict, G: list[str], perimetre: str, heure_choisie: int | None = None) -> str:
    """Réel des 12 dernières heures, rythme des 60 dernières minutes, puis prévision des 24 heures suivantes.
    Chaque point est placé au milieu de l'heure qu'il représente. Les heures d'aujourd'hui sont cliquables
    (filtre « Heure ») ; l'heure choisie est surlignée."""
    t_ref, J = b["t_ref"], b["J"]
    h0 = t_ref.replace(minute=0, second=0, microsecond=0)
    frac = (t_ref - h0).total_seconds() / 3600
    at = lambda k: h0 + timedelta(hours=k)
    df_h = d_horaire_recent(b["cle"], at(-12), h0)
    Hr = {}
    if not df_h.empty:
        d = df_h[(df_h["sens"] == "E") & df_h["gare"].isin(list(G))]
        for (j, h), v in d.groupby(["jour", "heure"])["nb"].sum().items():
            Hr[minuit(j) + timedelta(hours=int(h))] = float(v)
    hist = [Hr.get(at(k), 0.0) for k in range(-12, 0)]
    rythme = _somme(b["F"].get("m60", {}), G, "E")
    P = previsions_par_heure(b, G)
    prev = [P.get(at(k)) for k in range(1, 25)]
    dispo = [(k, p) for k, p in zip(range(1, 25), prev) if p is not None]

    pts = [(k + .5, v, False) for k, v in zip(range(-12, 0), hist)] + [(frac - .5, rythme, False)]
    pts += [(k + .5, p[0], True) for k, p in dispo]
    bande = [(k + .5, p[1], p[2]) for k, p in dispo if pd.notna(p[1]) and pd.notna(p[2])]
    vmax = max([v for _, v, _ in pts] + [h for _, _, h in bande] + [1])
    pas = graduation(vmax * 1.15)
    ymax = pas * 4
    W, H, g0, b0, t0 = 760, 232, 50, 26, 34
    X = lambda x: g0 + (x + 12) * (W - g0 - 14) / 37
    Y = lambda v: t0 + (1 - v / ymax) * (H - t0 - b0)
    trace = lambda ps: "M" + " L".join(f"{X(x):.1f},{Y(v):.1f}" for x, v in ps)
    axes = "".join(f'<line x1="{g0}" x2="{W - 14}" y1="{Y(i * pas):.1f}" y2="{Y(i * pas):.1f}" stroke="#E9EFF7"/>'
                   f'<text x="{g0 - 8}" y="{Y(i * pas) + 4:.1f}" text-anchor="end">{nb(i * pas)}</text>' for i in range(5))
    xs = "".join(f'<text x="{X(k):.1f}" y="{H - 6}" text-anchor="middle">{at(k):%H}h</text>' for k in range(-12, 25, 6))
    reel_pts = [(x, v) for x, v, f in pts if not f]
    svg = ""
    # Prévision en tronçons d'heures consécutives (une heure sans prévision coupe la courbe et la bande) ;
    # le premier tronçon part du point « maintenant ».
    troncons, cur, k_prec = [], [], 0
    for k, p in dispo:
        if cur and k != k_prec + 1:
            troncons.append(cur)
            cur = []
        cur.append((k, p))
        k_prec = k
    if cur:
        troncons.append(cur)
    for i, tr in enumerate(troncons):
        bornes = [(k + .5, p[1], p[2]) for k, p in tr if pd.notna(p[1]) and pd.notna(p[2])]
        if len(bornes) > 1:
            poly = (trace([(x, hb) for x, _, hb in bornes]) + " L"
                    + " L".join(f"{X(x):.1f},{Y(bb):.1f}" for x, bb, _ in reversed(bornes)) + " Z")
            svg += f'<path d="{poly}" fill="rgba(27,110,243,.12)" stroke="none"/>'
        ligne = ([reel_pts[-1]] if i == 0 and tr[0][0] == 1 else []) + [(k + .5, p[0]) for k, p in tr]
        if len(ligne) > 1:
            svg += (f'<path d="{trace(ligne)}" fill="none" stroke="#1B6EF3" stroke-width="2.6" stroke-dasharray="7 5" '
                    f'stroke-linejoin="round"/>')
    svg += f'<path d="{trace(reel_pts)}" fill="none" stroke="#0B1F55" stroke-width="2.2" stroke-linejoin="round"/>'
    xm = X(frac)
    mot = "Dernières données" if b["en_retard"] else "Maintenant"
    svg += (f'<line x1="{xm:.1f}" x2="{xm:.1f}" y1="{t0 - 6}" y2="{H - b0}" stroke="#7D142F" stroke-width="1.5"/>'
            f'<circle cx="{X(frac - .5):.1f}" cy="{Y(rythme):.1f}" r="4.5" fill="#7D142F" stroke="#fff" stroke-width="2"/>'
            f'<text x="{xm + 6:.1f}" y="{H - b0 - 6}" fill="#7D142F" font-weight="700" stroke="#fff" stroke-width="4" '
            f'stroke-linejoin="round" paint-order="stroke">{mot}</text>')
    for i in pics([v for _, v, _ in pts]):
        x, v, futur = pts[i]
        heure = at(math.floor(x)) if i != 12 else t_ref
        txt = f"{heure:%H}h · {nb(v)}"
        w = len(txt) * 6.4 + 14
        rx, ry = min(max(X(x) - w / 2, g0), W - 14 - w), max(2, Y(v) - 29)
        coul = ROUGE if futur else "#0B1F55"
        svg += (f'<circle cx="{X(x):.1f}" cy="{Y(v):.1f}" r="4.5" fill="{coul}" stroke="#fff" stroke-width="2"/>'
                f'<rect x="{rx:.1f}" y="{ry:.1f}" width="{w:.1f}" height="19" rx="6" fill="{coul}"/>'
                f'<text x="{rx + w / 2:.1f}" y="{ry + 13.5:.1f}" text-anchor="middle" fill="#fff" font-weight="700">{txt}</text>')
    bornes_h = {round(k + .5, 2): (p[1], p[2]) for k, p in dispo}
    for i, (x, v, futur) in enumerate(pts):
        if i == 12:
            h_ = h0
            titre_b, lib = f"Dernière heure reçue (jusqu'à {hh(t_ref)})", "Réel"
        else:
            h_ = at(math.floor(x))
            titre_b = f"{'Demain' if h_.date() > J else 'Aujourd’hui' if h_.date() == J else 'Hier'} {h_:%H}h–{h_ + timedelta(hours=1):%H}h"
            lib = "Prévision" if futur else "Réel"
        lo, hi = bornes_h.get(round(x, 2), (None, None)) if futur else (None, None)
        aujourd = h_.date() == J
        svg += survol(X(x), (W - g0 - 14) / 37 / 2, t0 - 6, H - b0, W, titre_b, [
            (ROUGE if futur else "#0B1F55", lib, f"{nb(v)} entrées"),
            ("#9DBBF5", "Intervalle", f"{nb(lo)} – {nb(hi)}" if futur and pd.notna(lo) and pd.notna(hi) else None)],
            clic=f"heure:{h_.hour}" if aujourd else "",
            aide=(f"Retirer le filtre sur {h_:%H}h" if h_.hour == heure_choisie else f"Filtrer la page sur {h_:%H}h–{h_ + timedelta(hours=1):%H}h")
            if aujourd else "")
    if heure_choisie is not None:  # heure choisie : colonne surlignée (si elle est dans la fenêtre du graphique)
        k = (minuit(J) + timedelta(hours=heure_choisie) - h0).total_seconds() / 3600
        if -12 <= k < 25:
            xa, xb = X(max(k, -12)), X(min(k + 1, 25))
            svg = (f'<rect x="{xa:.1f}" y="{t0 - 6}" width="{xb - xa:.1f}" height="{H - b0 - t0 + 6}" fill="rgba(125,20,47,.10)" '
                   f'stroke="#7D142F" stroke-width="1.5" rx="3"/>') + svg
    cible = cible_txt(perimetre, G)
    e24 = next((e for e in (evenement_du_jour(at(k).date()) for k in (1, 12, 24)) if e), None)
    tag_joj = f'<span class="tb-fc-tag joj">{esc(e24.court)}</span>' if e24 else ""
    leg_bande = '<span><i class="z"></i>Intervalle de prévision</span>' if bande else ""
    if dispo:
        k1, p1 = dispo[0]
        kp, pp = max(dispo, key=lambda kp_: kp_[1][0])
        jour_pic = "aujourd'hui" if at(kp).date() == J else "demain"
        total = sum(p[0] for _, p in dispo)
        # Heures de service sans prévision (les heures de fermeture n'en ont pas besoin)
        manque = [k for k in range(1, 25) if prev[k - 1] is None and en_service(at(k))]
        couv = f'<em> · {len(manque)} h de service sans prévision</em>' if manque else ""
        prevu_auj = sum(v for t, (v, _, _) in P.items() if t.date() == J and t < h0) + P.get(h0, (0.0,))[0] * frac
        reel_auj = _somme(b["F"].get("jour", {}), G, "E")
        ecart = (f'réel du jour : {pct(reel_auj, prevu_auj):+d} % vs. prévu' if prevu_auj > 0
                 else "pas de prévision pour la journée écoulée")
        cote = f"""
      <div class="pic"><small>Prochaine heure ({at(k1):%H}h–{at(k1 + 1):%H}h)</small><b>{nb(p1[0])} <em>entrées</em></b><span>{_delta(pct(p1[0], rythme), " %")} vs. rythme actuel</span></div>
      <div class="pic"><small>Pic prévu</small><b>{nb(pp[0])} <em>entrées/h</em></b><span>{jour_pic} à {at(kp):%H}h</span></div>
      <div class="pic"><small>Total prévu sur 24 h</small><b>{nb(total)} <em>entrées</em></b><span>{ecart}{couv}</span></div>"""
    else:
        cote = ('<div class="tb-fc-vide"><b>Aucune prévision</b> pour les 24 prochaines heures.<br>'
                'Vérifier que la table des prévisions couvre cette période (requête sql/2_previsions.sql).</div>')
    return f"""
<div class="tb-card tb-fc">
  <div class="tb-fc-h"><span class="tb-fc-tag">Prévision</span>{tag_joj}
    <div class="tb-ct">Fréquentation des 24 prochaines heures <span>(entrées par heure · {esc(cible)})</span></div>
    <div class="tb-pv-l"><span><i class="r"></i>Réel</span><span><i class="p"></i>Prévision{" (modèle avec effet événement)" if e24 else ""}</span>{leg_bande}<span><b class="pk"></b>Pics</span></div></div>
  <div class="tb-fc-b">
    <svg class="tb-svg" viewBox="0 0 {W} {H}" font-size="11" fill="#4A5F86" font-family="Plus Jakarta Sans, sans-serif">
      {axes}{xs}{svg}
    </svg>
    <div class="tb-fc-st">{cote}
    </div>
  </div>
  <div class="tb-jn">Cliquez sur une heure d’aujourd’hui pour filtrer la page sur cette heure ; les heures de demain s’affichent au survol.</div>
</div>"""


def html_top5(b: dict, G: list[str], perimetre: str = TOUTES, fh: dict | None = None) -> str:
    """Deux classements distincts : top 5 en entrées, top 5 en sorties (cumul du jour, ou heure choisie),
    chacun trié par son propre nombre de validations (barre = part de la gare n° 1). Tout le réseau est classé ;
    les gares du périmètre sont mises en évidence (ajoutées sous le top 5 si besoin) ; un clic filtre la page."""
    tous = b["options"][TOUTES]
    jour = b["F"].get("jour", {})
    choisies = set(G) if perimetre != TOUTES else set()

    def classement(sens: str, libelle: str, coul: str) -> str:
        vals = {g: (fh["val"].get(g, {}).get(sens, 0.0) if fh else _somme(jour, [g], sens)) for g in tous}
        total = sum(vals.values()) or 1
        ordre = sorted(tous, key=lambda g: vals[g], reverse=True)
        top = ordre[:5] + [g for g in ordre[5:] if g in choisies]
        mx = vals[ordre[0]] if ordre and vals[ordre[0]] else 1
        lignes = ""
        for g in top:
            r = ordre.index(g)
            etat = " tb-sel" if g in choisies else (" tb-pale" if choisies else "")
            aide = f"Retirer le filtre sur {g}" if g in choisies and len(choisies) == 1 else f"Filtrer la page sur {g}"
            fond, texte = (RANGS[r], "#fff") if r < 5 else ("#EEF2F8", "#22396E")
            lignes += (f'<div class="tb-t5 tb-cliq{etat}" data-clic="gare:{esc(g)}" aria-label="{esc(aide)}">'
                       f'<span class="tb-rang" style="background:{fond};color:{texte}">{r + 1}</span>'
                       f'<span class="nm" title="{esc(g)}">{esc(g)}</span>'
                       f'<div class="tb-t5-b"><span class="tb-barre" data-tip="{esc(g)} · {libelle.lower()} : {nb(vals[g])} ({round(vals[g] / total * 100)} %)"><span style="width:{vals[g] / mx * 100:.0f}%;background:{coul}"></span></span>'
                       f'<b>{nb(vals[g])}</b><small>{round(vals[g] / total * 100)} %</small></div></div>')
        part = "part de l’heure" if fh else "part du jour"
        return (f'<div class="tb-t5-col"><div class="tb-t5 tb-t5-h"><span>Rang</span><span>Gare</span>'
                f'<span><i style="background:{coul}"></i>{libelle} <em>· {part}</em></span></div>{lignes}</div>')

    titre = "Top 5 des gares" if len(tous) > 5 else "Classement des gares"
    quand = f"{lib_heure(fh)}{' · prévisions' if fh['statut'] == 'prevu' else ''}" if fh else "cumul du jour"
    return f"""
<div class="tb-card tb-pad">
  <div class="tb-ch"><div class="tb-ct">{titre} <span>({quand} · trié par nombre de validations · cliquez sur une gare pour filtrer)</span></div></div>
  <div class="tb-t5-g">{classement("E", "Entrées", "#17A97B")}{classement("S", "Sorties", "#1E87FC")}</div>
</div>"""


def html_flux(b: dict, G: list[str], perimetre: str = TOUTES, fh: dict | None = None) -> str:
    """Entrées et sorties par gare (60 dernières minutes, ou heure choisie) : tout le réseau,
    gares du périmètre en évidence ; un clic sur une gare filtre la page."""
    tous = b["options"][TOUTES]
    choisies = set(G) if perimetre != TOUTES else set()
    if fh:
        e = {g: fh["val"].get(g, {}).get("E", 0.0) for g in tous}
        s = {g: fh["val"].get(g, {}).get("S", 0.0) for g in tous}
        quand = lib_heure(fh)
    else:
        m60 = b["F"].get("m60", {})
        e = {g: _somme(m60, [g], "E") for g in tous}
        s = {g: _somme(m60, [g], "S") for g in tous}
        quand = f"60 dernières minutes, jusqu'à {hh(b['t_ref'])}"
    etat = lambda g: " tb-sel" if g in choisies else (" tb-pale" if choisies else "")
    aide = lambda g: f"Retirer le filtre sur {g}" if g in choisies and len(choisies) == 1 else f"Filtrer la page sur {g}"
    entete = (f'<div class="tb-ch"><div class="tb-ct">Flux par gare <span>({quand})</span></div>'
              '<div class="tb-leg"><span><i style="background:#17A97B"></i>Entrées</span>'
              '<span><i style="background:#1E87FC"></i>Sorties</span></div></div>')
    if len(tous) > 8:  # nombreuses gares : barres horizontales, une ligne par gare (noms lisibles)
        mx = max(list(e.values()) + list(s.values()) + [1])
        barre = lambda v, c, tip: (f'<div><span class="tb-barre" data-tip="{tip}"><span style="width:{v / mx * 100:.1f}%;background:{c}"></span></span>'
                                   f'<b>{nb(v)}</b></div>')
        lignes = "".join(f'<div class="tb-fh-r tb-cliq{etat(g)}" data-clic="gare:{esc(g)}" aria-label="{esc(aide(g))}">'
                         f'<span class="nm" title="{esc(g)}">{esc(g)}</span>'
                         f'{barre(e[g], "#17A97B", f"{esc(g)} · entrées : {nb(e[g])}")}{barre(s[g], "#1E87FC", f"{esc(g)} · sorties : {nb(s[g])}")}</div>' for g in tous)
        return (f'<div class="tb-card tb-pad">{entete}<div class="tb-fh">'
                '<div class="tb-fh-r tb-fh-h"><span>Gare</span><span>Entrées</span><span>Sorties</span></div>'
                f'{lignes}</div></div>')
    pas = graduation(max(list(e.values()) + list(s.values()) + [1]) * 1.1)
    haut = pas * 4
    grille = "".join(f'<div class="tb-gl" style="bottom:{i * 25}%"><span>{nb(i * pas)}</span></div>' for i in range(5))
    cols = f"grid-template-columns:repeat({len(tous)},minmax(0,1fr))"
    barres = "".join(
        f'<div class="tb-grp tb-cliq{etat(g)}" data-clic="gare:{esc(g)}" aria-label="{esc(aide(g))}">'
        f'<i style="height:{e[g] / haut * 100:.1f}%;background:#17A97B" data-tip="{esc(g)} · entrées : {nb(e[g])}"></i>'
        f'<i style="height:{s[g] / haut * 100:.1f}%;background:#1E87FC" data-tip="{esc(g)} · sorties : {nb(s[g])}"></i></div>' for g in tous)
    noms = "".join(f'<span class="tb-cliq{etat(g)}" data-clic="gare:{esc(g)}" aria-label="{esc(aide(g))}">{esc(g)}</span>' for g in tous)
    return f"""
<div class="tb-card tb-pad">
  {entete}
  <div class="tb-plot" style="{cols}">{grille}{barres}</div>
  <div class="tb-xl" style="{cols}">{noms}</div>
</div>"""


def texte_horaires(jour: date) -> str:
    hx = lambda h: f"{h % 24:02d}h"
    nuit = fin_nuit(jour)
    avant = f"Service prolongé jusqu'à {nuit:02d}h (événement de la veille) · " if nuit else ""
    e = next((x for x in evenements() if x.horaires and x.en_cours(jour)), None)
    if e:
        o, f = e.horaires
        fin = f"{hx(e.fin_service)} le lendemain" if e.fin_service else hx(f)
        return f"{avant}Horaires {e.court} : {hx(o)} – {fin}, 7 j/7, dimanches compris"
    (o1, f1), (o7, f7) = HORAIRES_NORMAUX[0], HORAIRES_NORMAUX[6]
    return f"{avant}Horaires habituels : {hx(o1)} – {hx(f1)} du lundi au samedi, {hx(o7)} – {hx(f7)} le dimanche"


def heures_affichees() -> list[int]:
    plages = list(HORAIRES_NORMAUX) + [e.horaires for e in evenements() if e.horaires]
    return list(range(min(o for o, _ in plages), max(f for _, f in plages)))


def html_heatmap(b: dict, G: list[str], mode: str, heure: int | None = None) -> str:
    """Affluence moyenne par jour de la semaine et par heure, sur les semaines de référence.
    La moyenne d'un jour de semaine ne compte que les jours où des validations ont été reçues.
    Chaque case est cliquable (filtre « Heure ») ; la colonne de l'heure choisie est encadrée."""
    J, N, now = b["J"], b["N"], b["now"]
    df = d_horaire_historique(b["cle"], minuit(J - timedelta(days=7 * N)), minuit(J))
    if df.empty:
        return f'<div class="tb-vide-b">Pas encore de validations sur les {N} dernières semaines.</div>'
    sens = {"Entrées": "E", "Sorties": "S"}.get(mode, "ES")
    unite = {"Entrées": "entrées", "Sorties": "sorties"}.get(mode, "passages")
    n_js = Counter(j.weekday() for j in set(df["jour"]))
    d = df[df["sens"].isin(list(sens)) & df["gare"].isin(list(G))]
    tot = Counter()
    for (j, h), v in d.groupby(["jour", "heure"])["nb"].sum().items():
        tot[(j.weekday(), int(h))] += float(v)
    HE = heures_affichees()
    M = [[tot[(js, h)] / n_js[js] if n_js[js] else 0.0 for h in HE] for js in range(7)]
    mx = max(max(r) for r in M) or 1
    cases = ""
    for js, jour in enumerate(JOURS_C):
        o, f = HORAIRES_NORMAUX[js]
        cases += f"<span>{jour}</span>"
        for h, v in zip(HE, M[js]):
            if v < .5 and not o <= h < f:
                cases += f'<i class="ferme" data-tip="{jour} {h}h · fermé"></i>'
                continue
            vif = ";outline:2px solid #0B1F55;outline-offset:1px" if (js, h) == (now.weekday(), now.hour) else ""
            choix = ";box-shadow:inset 0 0 0 1.5px #fff,0 0 0 2px #7D142F" if h == heure else ""
            aide = f"Retirer le filtre sur {h:02d}h" if h == heure else f"Filtrer la page sur {h:02d}h–{(h + 1) % 24:02d}h"
            cases += (f'<i style="background:{couleur_echelle(v / mx)}{vif}{choix}" data-tip="{jour} {h}h · {nb(v)} {unite}/h en moyenne" '
                      f'data-clic="heure:{h}" aria-label="{aide}"></i>')
    cases += "<span></span>" + "".join(f'<span class="hx{" sel" if h == heure else ""}">{h}h</span>' if h % 2 or h == heure
                                       else "<span></span>" for h in HE)
    leg = "".join(f'<span><i style="background:{couleur_echelle(v)}"></i>{n}</span>'
                  for n, v in (("Faible", .1), ("Modérée", .45), ("Élevée", .75), ("Très élevée", 1)))
    leg += '<span><i class="ferme"></i>Fermé</span>'
    leg += '<span><i style="background:#fff;outline:2px solid #0B1F55;border-radius:2px"></i>Maintenant</span>'
    grille = f"grid-template-columns:34px repeat({len(HE)},minmax(0,1fr))"
    return f'<div class="tb-heat" style="{grille}">{cases}</div><div class="tb-hl">{leg}</div>'


# — Serpent de charge —
def nom_troncon(i: int, sens: int) -> str:
    return f"{NOMS[i]} → {NOMS[i + 1]}" if sens > 0 else f"{NOMS[i + 1]} → {NOMS[i]}"


def idx_troncon(t: dict) -> int:
    return min(int(pk_vers_idx(t["pk"])), len(NOMS) - 2)


def html_charge_kpis(trains: list[dict], charges: dict, ch: dict, sens_vis: tuple, sel: dict | None = None,
                     tous: list[dict] | None = None) -> str:
    """4 indicateurs du serpent de charge ; ils portent sur la sélection (tronçon, gare ou train) s'il y en a une."""
    tous = tous if tous is not None else trains
    if sel and sel["t"] == "troncon":
        i, sn = sel["i"], sel["sens"]
        flux = (ch["aller"] if sn > 0 else ch["retour"])[i]
        p = (ch["pct_a"] if sn > 0 else ch["pct_r"])[i]
        offre = (ch["freq_a"] if sn > 0 else ch["freq_r"]) * CAPACITE_RAME
        dessus = [t for t in tous if t["sens"] == sn and idx_troncon(t) == i]
        amont = [t for t in tous if t["sens"] == sn and (pk_vers_idx(t["pk"]) < i if sn > 0 else pk_vers_idx(t["pk"]) > i + 1)]
        return '<div class="tb-kpis">' + "".join([
            carte_kpi("groupe", "#D9F5EA", "#12B97A", "Voyageurs sur le tronçon <em>(par heure)</em>", nb(flux),
                      f'<span class="sm">{esc(nom_troncon(i, sn))} · fenêtre de 60 min</span>'),
            carte_kpi("pourcent", "#E3F0FE", "#0A6CF5", "Taux de charge du tronçon",
                      f'<span style="color:{niveau(p)}">{round(p)} %</span>', f'<span class="sm">{nb(offre)} places/h dans ce sens</span>'),
            carte_kpi("train", "#F6E5EA", ROUGE, "Trains sur ce tronçon", f"{len(dessus)}",
                      f'<span class="sm">{len(amont)} autre(s) vont le traverser</span>'),
            carte_kpi("reseau", "#E3F0FE", "#0A66F0", "Places disponibles <em>(par heure)</em>", nb(max(0.0, offre - flux)),
                      f'<span class="sm">sur {nb(offre)} offertes</span>'),
        ]) + "</div>"
    if sel and sel["t"] == "gare":
        g = NOMS.index(sel["g"])
        att = sorted(((m, t) for t in tous if (m := passage_gare(t, g)) is not None and m <= 30), key=lambda x: x[0])
        moy = sum(charges[t["id"]][1] for _, t in att) / len(att) if att else None
        return '<div class="tb-kpis">' + "".join([
            carte_kpi("entree", "#D9F5EA", "#12B97A", f"Montées <em>(60 min · {esc(sel['g'])})</em>", nb(ch["E"][g]),
                      '<span class="sm">voyageurs entrés en gare</span>'),
            carte_kpi("sortie", "#E3F0FE", "#0A6CF5", f"Descentes <em>(60 min · {esc(sel['g'])})</em>", nb(ch["S"][g]),
                      '<span class="sm">voyageurs sortis de la gare</span>'),
            carte_kpi("train", "#F6E5EA", ROUGE, "Trains attendus <em>(30 min)</em>", f"{len(att)}",
                      f'<span class="sm">prochain : {esc(att[0][1]["id"])} {dans_txt(att[0][0])}</span>' if att
                      else '<span class="sm">aucun dans les 30 minutes</span>'),
            carte_kpi("pourcent", "#E3F0FE", "#0A66F0", "Charge des trains attendus",
                      f'<span style="color:{niveau(moy)}">{round(moy)} %</span>' if moy is not None else "—",
                      '<span class="sm">moyenne estimée, à bord aujourd’hui</span>'),
        ]) + "</div>"
    if sel and sel["t"] == "train":
        t = next(x for x in tous if x["id"] == sel["id"])
        voy, p = charges[t["id"]]
        st_, c = statut(t)
        return '<div class="tb-kpis">' + "".join([
            carte_kpi("groupe", "#D9F5EA", "#12B97A", f"Voyageurs à bord <em>(train {esc(t['id'])})</em>", nb(voy),
                      f'<span class="sm">{ligne(t)} · estimation</span>'),
            carte_kpi("pourcent", "#E3F0FE", "#0A6CF5", "Taux de charge", f'<span style="color:{niveau(p)}">{round(p)} %</span>',
                      f'<span class="sm">{CAPACITE_RAME} places par rame</span>'),
            carte_kpi("epingle", "#F6E5EA", ROUGE, "Position", f'<span class="vfs">{esc(t["position"])}</span>',
                      f'<span class="sm">prochain arrêt : {esc(t["prochain"])}</span>'),
            carte_kpi("reveil", "#E3F0FE", "#0A66F0", "Écart à l’horaire", ecart_txt(t), f'<span class="sm">{st_}</span>'),
        ]) + "</div>"
    n = len(trains)
    bord = sum(charges[t["id"]][0] for t in trains)
    taux = bord / (n * CAPACITE_RAME) * 100 if n else 0
    segs = []
    for i in range(len(NOMS) - 1):
        if 1 in sens_vis:
            segs.append((f"{NOMS[i]} → {NOMS[i + 1]}", ch["pct_a"][i], ch["aller"][i]))
        if -1 in sens_vis:
            segs.append((f"{NOMS[i + 1]} → {NOMS[i]}", ch["pct_r"][i], ch["retour"][i]))
    nom, p, f = max(segs, key=lambda x: x[1])
    return '<div class="tb-kpis">' + "".join([
        carte_kpi("groupe", "#D9F5EA", "#12B97A", "Voyageurs à bord <em>(estimés)</em>", nb(bord),
                  f'<span class="sm">dans {n} train(s) en ligne</span>'),
        carte_kpi("pourcent", "#E3F0FE", "#0A6CF5", "Taux de charge moyen", f"{round(taux)} %",
                  f'<span class="sm">{CAPACITE_RAME} places par rame</span>'),
        carte_kpi("reseau", "#F6E5EA", ROUGE, "Tronçon le plus chargé", f"{round(p)} %",
                  f'<span class="sm">{nom} · {nb(f)} voy./h</span>'),
        carte_kpi("train", "#E3F0FE", "#0A66F0", "Trains en circulation", f"{n}",
                  f'<span class="sm">{dec(ch["freq"])} trains/h par sens (GTFS) · parc {PARC_RAMES} rames</span>'),
    ]) + "</div>"


def html_serpent(ch: dict, sens_vis: tuple, sel: dict | None = None, tous: list[dict] | None = None) -> str:
    """Serpent de charge : chaque case (tronçon) et chaque nom de gare est cliquable ; la sélection est encadrée,
    le reste estompé."""
    n = len(NOMS) - 1
    dense = n > 6
    g_sel = sel["g"] if sel and sel["t"] == "gare" else None
    t_sel = next((t for t in (tous or []) if sel and sel["t"] == "train" and t["id"] == sel["id"]), None)
    etiquettes = "".join(
        f'<span class="{"bas" if dense and i % 2 else ""}{" sel" if nom == g_sel else ""}" style="left:{i / n * 100:.2f}%" '
        f'data-clic="gare:{esc(nom)}" aria-label="{"Retirer le filtre" if nom == g_sel else "Filtrer la page sur la gare " + esc(nom)}">{esc(nom)}</span>'
        for i, nom in enumerate(NOMS))

    def etat(i: int, sn: int) -> str:
        if not sel:
            return ""
        if sel["t"] == "troncon":
            return " sel" if (i, sn) == (sel["i"], sel["sens"]) else " pale"
        if sel["t"] == "gare":
            g = NOMS.index(g_sel)
            return "" if i in (g - 1, g) else " pale"
        if t_sel:
            k = idx_troncon(t_sel)
            devant = (i >= k) if t_sel["sens"] > 0 else (i <= k)
            return (" sel" if i == k else "") if sn == t_sel["sens"] and devant else " pale"
        return ""

    def rangee(lib, pcts, flux, sn):
        return f'<div class="s">{lib}</div>' + "".join(
            f'<div class="c{etat(i, sn)}" data-tip="{esc(nom_troncon(i, sn))} · {nb(v)} voyageurs/h · {round(p)} %" '
            f'data-clic="troncon:{i}:{sn}" aria-label="Tronçon {esc(nom_troncon(i, sn))}"><i style="background:{niveau(p)}"></i>'
            f'<small>{round(p)} %{"" if dense else f" · {nb(v)} voy./h"}</small></div>'
            for i, (p, v) in enumerate(zip(pcts, flux)))

    rangs = ((rangee("Dakar → AIBD", ch["pct_a"], ch["aller"], 1) if 1 in sens_vis else "")
             + (rangee("AIBD → Dakar", ch["pct_r"], ch["retour"], -1) if -1 in sens_vis else ""))
    grille = f"grid-template-columns:96px repeat({n},minmax(0,1fr))"
    return f"""
<div class="tb-card tb-pad">
  <div class="tb-ch"><div class="tb-ct">Charge par tronçon <span>(dernière fenêtre validée · 60 min · cliquez sur un tronçon ou une gare)</span></div>
    <span class="tb-ctrl-t">Offre : {dec(ch["freq"])} trains/h par sens × {CAPACITE_RAME} places{" · survoler un tronçon pour le détail" if dense else ""}</span></div>
  <div class="tb-serp" style="{grille}"><div></div><div class="noms{" dense" if dense else ""}">{etiquettes}</div>{rangs}</div>
</div>"""


def html_detail_charge(trains: list[dict], charges: dict, sel: dict | None = None, passages: dict | None = None) -> str:
    """Détail par train : une ligne cliquable par train (sélection). passages = {id : minutes} quand une gare
    est choisie (colonne « Passage à … » à la place de « Prochain arrêt »)."""
    t_sel = sel["id"] if sel and sel["t"] == "train" else None
    g_sel = sel["g"] if sel and sel["t"] == "gare" else None
    lignes = ""
    for t in trains:
        voy, p = charges[t["id"]]
        s_, c = statut(t)
        quand = dans_txt(passages[t["id"]]) if passages and t["id"] in passages else esc(t["prochain"])
        aide = "Retirer le filtre" if t["id"] == t_sel else f"Filtrer la page sur le train {t['id']}"
        lignes += (f'<tr data-clic="train:{esc(t["id"])}" aria-label="{esc(aide)}"{" class=\"sel\"" if t["id"] == t_sel else ""}>'
                   f'<td><span class="tb-tag" style="background:{t["couleur"]}">{esc(t["id"])}</span></td><td class="lg">{ligne(t)}</td>'
                   f'<td>{esc(t["position"])}</td><td>{quand}</td><td style="font-weight:600">{nb(voy)}</td>'
                   f'<td><div class="tb-cg"><span class="tb-barre" data-tip="Train {esc(t["id"])} · {nb(voy)} voyageurs · {round(p)} %"><span style="width:{min(p, 100):.0f}%;background:{niveau(p)}"></span></span>'
                   f'<b>{round(p)} %</b></div></td><td><span class="tb-st {c}">{ICO["train"]}{s_}</span></td></tr>')
    if not trains:
        lignes = '<tr><td colspan="7" style="text-align:center;color:#5B6E93">Aucun train ne correspond au filtre.</td></tr>'
    cols = "".join(f'<col style="width:{w}%">' for w in (9, 15, 21, 14, 11, 17, 13))
    titre = (f"Trains attendus à {esc(g_sel)} <span>(les deux sens, par ordre d’arrivée)</span>" if g_sel else
             f"Trains qui vont traverser le tronçon <span>({esc(nom_troncon(sel['i'], sel['sens']))})</span>" if sel and sel["t"] == "troncon"
             else "Détail par train <span>(cliquez sur un train)</span>")
    return f"""
<div class="tb-card tb-pad">
  <div class="tb-ct">{titre}</div>
  <table class="tb-tab tb-tab-c"><colgroup>{cols}</colgroup>
    <thead><tr><th>Train</th><th>Ligne</th><th>Position</th><th>{"Passage à " + esc(g_sel) if g_sel else "Prochain arrêt"}</th><th>Voyageurs (est.)</th><th>Charge</th><th>Statut</th></tr></thead>
    <tbody>{lignes}</tbody></table>
</div>"""


def html_montees(ch: dict, sel: dict | None = None) -> str:
    """Montées / descentes par gare : une ligne cliquable par gare ; gare (ou gares du tronçon) choisie(s) en évidence."""
    mx = max(ch["E"] + ch["S"]) or 1
    barre = lambda v, c, tip: (f'<div class="tb-md-c"><span class="tb-barre" data-tip="{tip}"><span style="width:{v / mx * 100:.0f}%;background:{c}"></span></span>'
                               f'<b>{nb(v)}</b></div>')
    if sel and sel["t"] == "gare":
        choisies = {sel["g"]}
    elif sel and sel["t"] == "troncon":
        choisies = {NOMS[sel["i"]], NOMS[sel["i"] + 1]}
    else:
        choisies = set()
    etat = lambda n: " tb-sel" if n in choisies else (" tb-pale" if choisies else "")
    rangs = "".join(f'<div class="tb-md tb-cliq{etat(n)}" data-clic="gare:{esc(n)}" aria-label="Filtrer la page sur la gare {esc(n)}">'
                    f'<span>{esc(n)}</span>{barre(e, "#17A97B", f"{esc(n)} · montées : {nb(e)}")}{barre(s, "#1E87FC", f"{esc(n)} · descentes : {nb(s)}")}</div>'
                    for n, e, s in zip(NOMS, ch["E"], ch["S"]))
    return ('<div class="tb-card tb-pad"><div class="tb-ct">Montées / descentes <span>(fenêtre validée de 60 min)</span></div>'
            '<div class="tb-md tb-md-t"><span></span><span>Montées</span><span>Descentes</span></div>' + rangs + '</div>')


# — Écran TV (fréquentation en grand, pour les écrans muraux) —
CSS_TV = r"""
.block-container, [data-testid="stMainBlockContainer"] { padding: 0 !important; max-width: none !important; }
[data-testid="stAppViewContainer"], [data-testid="stMain"] { overflow: hidden; }
.st-key-quitter_tv { position: fixed !important; right: 10px; bottom: 6px; z-index: 1001; width: auto !important; opacity: .25; transition: opacity .15s; }
.st-key-quitter_tv:hover { opacity: 1; }
.st-key-quitter_tv button { min-height: 0 !important; padding: 3px 10px !important; border: 1px solid #DCE6F2 !important; border-radius: 8px !important;
  background: #fff !important; color: #4A5F86 !important; }
.st-key-quitter_tv button p { font-size: 11px !important; font-weight: 600; }
/* Écran conçu pour 1920 × 1080. Le petit script AJUSTE_TV calcule le zoom pour qu'il tienne en entier
   dans la fenêtre (largeur ET hauteur) ; les règles ci-dessous ne servent que si le script ne s'exécute pas. */
.stApp, [data-testid="stAppViewContainer"] { background: #F4F8FD !important; }
[data-testid="stIFrame"], .stElementContainer:has(> iframe[height="0"]), .element-container:has(iframe[height="0"]) { display: none !important; }
.tvx-w { margin-top: -20px; display: flex; justify-content: center; }
.tvx { width: 1920px; height: 1080px; overflow: hidden; background: #F4F8FD; color: #0B1F55; zoom: .66; }
@media (min-width: 1360px) { .tvx { zoom: .708; } }
@media (min-width: 1440px) { .tvx { zoom: .75; } }
@media (min-width: 1536px) { .tvx { zoom: .8; } }
@media (min-width: 1600px) { .tvx { zoom: .833; } }
@media (min-width: 1680px) { .tvx { zoom: .875; } }
@media (min-width: 1920px) { .tvx { zoom: 1; } }
@media (min-width: 2560px) { .tvx { zoom: 1.333; } }
@media (min-width: 3840px) { .tvx { zoom: 2; } }
@media (max-height: 1000px) and (min-width: 1680px) { .tvx { zoom: .9; } }
@media (max-height: 900px) and (min-width: 1440px) { .tvx { zoom: .8; } }
@media (max-height: 800px) { .tvx { zoom: .7; } }
@media (max-height: 700px) { .tvx { zoom: .6; } }
.tvx * { box-sizing: border-box; }
.tvx .n { font-weight: 600; font-variant-numeric: tabular-nums; letter-spacing: -.01em; }
/* En-tête : même charte que les autres pages (fond clair, titre bleu nuit, bannière Ayo à droite) */
.tvx-h { position: relative; display: flex; align-items: center; gap: 28px; height: 112px; padding: 0 0 0 30px; overflow: hidden;
  background: linear-gradient(90deg, #F8FBFF 0%, #F3F8FE 55%, #EBF4FE 100%); border-bottom: 1px solid #E3EBF5; box-shadow: 0 8px 18px -14px rgba(16,42,90,.25); }
.tvx-logo { flex: none; display: flex; align-items: center; }
.tvx-logo img { display: block; width: auto; height: 68px; }
.tvx-sep { flex: none; width: 1px; height: 58px; background: #D5E0EE; }
.tvx-t b { display: block; font-size: 30px; font-weight: 800; letter-spacing: -.02em; line-height: 1.15; white-space: nowrap; }
.tvx-t span { display: block; margin-top: 6px; font-size: 16px; font-weight: 500; color: #1B3266; white-space: nowrap; }
.tvx-live { flex: none; display: flex; flex-direction: column; gap: 10px; }
.tvx-live-l { display: flex; align-items: center; gap: 10px; font-size: 15px; font-weight: 600; white-space: nowrap; }
.tvx-live-l i { width: 10px; height: 10px; border-radius: 50%; }
.tvx-live-d { display: flex; align-items: center; gap: 8px; font-size: 14px; color: #3D5585; white-space: nowrap; }
.tvx-live-d svg { width: 15px; height: 15px; }
.tvx-joj { flex: none; padding: 8px 16px; border-radius: 999px; background: #7D142F; color: #fff; font-size: 15px; font-weight: 700; letter-spacing: .02em; white-space: nowrap; }
.tvx-clock { flex: none; margin-left: auto; text-align: right; }
.tvx-clock b { display: block; font-size: 42px; font-weight: 600; line-height: 1; letter-spacing: -.02em; font-variant-numeric: tabular-nums; }
.tvx-clock span { font-size: 14px; color: #3D5585; }
.tvx-h img.banniere { flex: none; align-self: flex-end; width: auto; height: 108px; margin-right: 18px; }
.tvx-p { display: grid; grid-template-rows: 172px minmax(0, 1fr) 104px; gap: 16px; height: 968px; padding: 18px 24px 20px; }
.tvx-carte { background: #fff; border: 1px solid #EBF1F8; border-radius: 16px; box-shadow: 0 1px 2px rgba(16,42,90,.04), 0 6px 18px rgba(16,42,90,.05); }
.tvx-ct { display: flex; align-items: baseline; gap: 12px; font-size: 20px; font-weight: 700; white-space: nowrap; }
.tvx-ct small { min-width: 0; overflow: hidden; text-overflow: ellipsis; font-size: 14px; font-weight: 400; color: #22396E; }
/* 4 indicateurs : pastille ronde colorée + valeur + mini-courbe, comme les cartes de la page Fréquentation */
.tvx-k { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 16px; }
.tvx-kt { position: relative; display: flex; gap: 18px; padding: 22px 24px; min-width: 0; overflow: hidden; }
.tvx-vague { position: absolute; right: 0; bottom: 0; width: 100%; height: 100%; pointer-events: none; }
.tvx-ic { flex: none; display: grid; place-items: center; width: 58px; height: 58px; border-radius: 50%; }
.tvx-ic svg { width: 30px; height: 30px; }
.tvx-kx { min-width: 0; flex: 1; }
.tvx-kl { font-size: 16px; font-weight: 500; white-space: nowrap; } .tvx-kl em { font-style: normal; color: #3D5585; }
.tvx-kv { margin: 6px 0 10px; font-size: 50px; line-height: 1.05; white-space: nowrap; }
.tvx-kv u { text-decoration: none; margin-left: 8px; font-size: 18px; color: #4A5F86; }
.tvx-kd { display: flex; align-items: center; gap: 8px; font-size: 15px; color: #22396E; white-space: nowrap; overflow: hidden; }
.tvx-kd .ch { padding: 3px 10px; border-radius: 999px; font-weight: 600; }
.tvx-sp { position: absolute; right: 22px; top: 62px; overflow: visible; }
.ch.up { background: #E3F6EE; color: #12915F; } .ch.down { background: #FBE9ED; color: #7D142F; } .ch.eq { background: #EEF2F8; color: #4A5F86; }
.tvx .up { color: #12915F; } .tvx .down { color: #7D142F; } .tvx .eq { color: #4A5F86; }
.tvx-kt.fort { border: 0; color: #fff; background: radial-gradient(120% 120% at 100% 0%, #9B2347 0%, #7D142F 45%, #63102A 100%); box-shadow: 0 10px 26px rgba(125,20,47,.22); }
.tvx-kt.fort .tvx-ic { background: rgba(255,255,255,.16); color: #fff; } 
.tvx-kt > .tvx-ic, .tvx-kt > .tvx-kx { position: relative; }
.tvx-kt.fort .tvx-kl em, .tvx-kt.fort .tvx-kd { color: #F5DCE3; } .tvx-kt.fort .tvx-kv u { color: #F5DCE3; }
.tvx-m { display: grid; grid-template-columns: minmax(0, 1.46fr) minmax(0, .8fr) minmax(0, 1.2fr); gap: 16px; min-height: 0; }
/* Gares les plus affluentes : même bloc que la page Fréquentation */
.tvx-bloc { position: relative; overflow: hidden; display: flex; flex-direction: column; min-height: 0; padding: 18px 20px 16px; border-radius: 18px; color: #fff;
  background: radial-gradient(120% 90% at 100% 0%, #9B2347 0%, #7D142F 45%, #63102A 100%); box-shadow: 0 8px 22px rgba(125,20,47,.18); }
.tvx-deco { position: absolute; right: -24px; top: -34px; width: 300px; opacity: .13; filter: brightness(0) invert(1); pointer-events: none; }
.tvx-bt { position: relative; display: flex; align-items: center; gap: 14px; }
.tvx-bt .ic { flex: none; display: grid; place-items: center; width: 50px; height: 50px; border-radius: 13px; background: rgba(255,255,255,.14); }
.tvx-bt .ic svg { width: 28px; height: 28px; }
.tvx-bt b { display: block; font-size: 19px; font-weight: 800; letter-spacing: .02em; }
.tvx-bt span { display: block; margin-top: 3px; font-size: 14px; color: #F5DCE3; }
.tvx-bg { position: relative; flex: 1; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; margin-top: 14px; min-height: 0; }
.tvx-ac { display: flex; flex-direction: column; min-width: 0; background: #fff; border-radius: 14px; color: #0B1F55; overflow: hidden; box-shadow: 0 4px 14px rgba(30,10,20,.16); }
.tvx-ah { display: flex; justify-content: space-between; align-items: center; padding: 14px 14px 0; }
.tvx-tag { display: inline-flex; align-items: center; gap: 7px; padding: 7px 14px 7px 11px; border-radius: 999px; color: #fff; font-size: 13px; font-weight: 800; }
.tvx-tag svg { width: 17px; height: 17px; }
.tvx-ah em { font-style: normal; font-size: 17px; font-weight: 600; }
.tvx-at { display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 6px 16px 10px; }
.tvx-ag { display: flex; align-items: center; gap: 6px; font-size: 22px; font-weight: 800; color: #7D142F; white-space: nowrap; overflow: hidden; max-width: 250px; }
.tvx-ag i { flex: none; display: grid; place-items: center; width: 26px; height: 26px; margin-right: 6px; border-radius: 50%; background: #7D142F;
  font-style: normal; font-size: 13px; font-weight: 700; color: #fff; } .tvx-ag span { overflow: hidden; text-overflow: ellipsis; }
.tvx-an { display: flex; align-items: center; gap: 10px; margin-top: 2px; }
.tvx-an b { font-size: 44px; line-height: 1.05; white-space: nowrap; }
.tvx-an span { font-size: 13px; font-weight: 600; color: #4A5F86; line-height: 1.25; }
.tvx-at svg.anneau { flex: none; }
.tvx-als { flex: 1; display: flex; flex-direction: column; justify-content: space-around; padding: 6px 16px; border-top: 1px solid #EDF1F7; }
.tvx-al { display: grid; grid-template-columns: 18px minmax(0, 1fr) 92px 52px; gap: 10px; align-items: center; font-size: 17px; color: #22396E; }
.tvx-al i { font-style: normal; color: #7F93B3; font-weight: 700; }
.tvx-al span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tvx-al div { height: 8px; border-radius: 4px; background: #EEF3F9; overflow: hidden; } .tvx-al u { display: block; height: 100%; border-radius: 4px; }
.tvx-al b { text-align: right; color: #0B1F55; }
.tvx-ap { display: flex; align-items: center; justify-content: center; gap: 8px; padding: 11px; background: #F8FAFD; border-top: 1px solid #EDF1F7; font-size: 15px; color: #22396E; }
.tvx-ap svg { width: 18px; height: 18px; color: #7D142F; }
.tvx-vide { flex: 1; display: grid; place-items: center; padding: 20px; font-size: 17px; color: #5B6E93; text-align: center; }
/* Top 5 du jour */
.tvx-cum { display: flex; flex-direction: column; min-height: 0; padding: 18px 20px 12px; }
.tvx-cu-t { display: flex; align-items: center; gap: 8px; margin-top: 8px; padding-top: 10px; border-top: 1px solid #EDF1F7; font-size: 14px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; color: #22396E; }
.tvx-cu-t svg { width: 18px; height: 18px; }
.tvx-cu { flex: 1; display: grid; grid-template-columns: 28px minmax(0, 1fr) auto 40px; column-gap: 10px; align-items: center; align-content: center; font-size: 17px; }
.tvx-cu i { display: grid; place-items: center; width: 28px; height: 28px; border-radius: 50%; font-style: normal; font-size: 13px; font-weight: 700; }
.tvx-cu span { font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tvx-cu small { font-size: 13px; color: #4A5F86; text-align: right; }
.tvx-cu div { grid-column: 2 / 5; height: 5px; margin-top: 3px; border-radius: 3px; background: #EEF3F9; overflow: hidden; }
.tvx-cu u { display: block; height: 100%; border-radius: 3px; }
/* Réel vs prévision : mêmes couleurs que le graphique de prévision de la page Fréquentation */
.tvx-cb { display: flex; flex-direction: column; min-height: 0; padding: 18px 20px 16px; }
.tvx-lg { display: flex; gap: 16px; margin-left: auto; font-size: 13px; font-weight: 500; color: #22396E; }
.tvx-lg span { display: flex; align-items: center; gap: 7px; } .tvx-lg u { width: 26px; height: 0; border-top: 3px solid; }
.tvx-gr { flex: 1; min-height: 0; margin-top: 6px; }
.tvx-gr { display: flex; flex-direction: column; }
.tvx-gr > svg { display: block; flex: 1; min-height: 0; width: 100%; height: auto; }
.tvx-gr .tb-jl { flex: none; display: flex; flex-wrap: wrap; gap: 6px 18px; margin-top: 6px; font-size: 13.5px; color: #22396E; }
.tvx-gr .tb-jl span { display: inline-flex; align-items: center; gap: 7px; } .tvx-gr .tb-jl i { width: 22px; height: 4px; border-radius: 2px; }
.tvx-gr .tb-jl em { font-style: normal; color: #5B6E93; }
.tvx-pv { display: grid; grid-template-columns: 1.25fr 1fr 1fr; gap: 10px; margin-top: 8px; }
.tvx-pv > div { min-width: 0; padding: 10px 14px; border-radius: 12px; background: #F3F8FE; border: 1px solid #E1ECFA; }
.tvx-pv small { display: block; font-size: 12.5px; font-weight: 600; color: #1B3266; white-space: nowrap; }
.tvx-pv b { display: block; margin: 2px 0; font-size: 28px; line-height: 1.1; color: #0B1F55; white-space: nowrap; }
.tvx-pv span { display: block; font-size: 12.5px; color: #4A5F86; white-space: nowrap; }
.tvx-pv .ok { display: flex; align-items: center; gap: 12px; padding: 4px 12px 4px 4px; background: #EEF9F4; border-color: #CDEEDF; }
.tvx-pv .ok svg { flex: none; } .tvx-pv .ok small { font-size: 14px; color: #0B7A55; } .tvx-pv .ok span { font-size: 13px; line-height: 1.35; }
/* À retenir */
.tvx-r { position: relative; display: flex; align-items: stretch; overflow: hidden; background: linear-gradient(90deg, #fff 60%, #FBF1F4 100%); }
.tvx-r > :not(.tvx-vague) { position: relative; }
.tvx-et { flex: none; display: flex; flex-direction: column; justify-content: center; gap: 2px; width: 220px; padding: 0 40px 0 26px; color: #fff;
  background: radial-gradient(120% 140% at 0% 0%, #9B2347 0%, #7D142F 55%, #63102A 100%); clip-path: polygon(0 0, 100% 0, 86% 100%, 0 100%); }
.tvx-et small { font-size: 12px; font-weight: 600; letter-spacing: .12em; color: #F5DCE3; } .tvx-et b { font-size: 20px; font-weight: 800; }
.tvx-f { flex: 1; min-width: 0; display: flex; align-items: center; gap: 16px; padding: 0 24px; }
.tvx-f + .tvx-f { border-left: 1px solid #EBF1F8; }
.tvx-f .ic { flex: none; display: grid; place-items: center; width: 50px; height: 50px; border-radius: 50%; }
.tvx-f .ic svg { width: 26px; height: 26px; }
.tvx-f b { font-size: 36px; white-space: nowrap; }
.tvx-f span { min-width: 0; font-size: 15px; line-height: 1.35; color: #22396E; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tvx-f span strong { display: block; font-size: 17px; font-weight: 700; color: #0B1F55; overflow: hidden; text-overflow: ellipsis; }
.tvx-err { padding: 24px; zoom: 1.5; }
"""

CAL_TV = _svg('<rect x="3.5" y="5" width="17" height="15.5" rx="2.5"/><path d="M3.5 10h17M8 3v4M16 3v4"/>', 2)
TV_ENTREE, TV_SORTIE = "#126F57", "#1F6FB8"
# Ajuste le zoom de l'écran TV à la fenêtre : zoom = min(largeur / 1920, hauteur disponible / 1080).
# Exécuté dans un cadre invisible de la même origine ; il agit sur la page et se réapplique à chaque
# rafraîchissement des données et à chaque redimensionnement de la fenêtre.
AJUSTE_TV = """<script>
(function () {
  const w = window.parent, d = w.document;
  if (w.__tvxAjuste) { w.__tvxAjuste(); return; }
  w.__tvxAjuste = function () {
    d.querySelectorAll('.tvx').forEach(function (el) {
      el.style.zoom = 1;
      const haut = Math.max(el.getBoundingClientRect().top, 0);
      const z = Math.min(w.innerWidth / 1920, (w.innerHeight - haut - 4) / 1080);
      el.style.zoom = Math.max(z, .3).toFixed(4);
    });
  };
  w.addEventListener('resize', w.__tvxAjuste);
  new w.MutationObserver(function () { if (d.querySelector('.tvx:not([style])')) w.__tvxAjuste(); })
    .observe(d.body, {childList: true, subtree: true});
  w.__tvxAjuste();
})();
</script>"""
# Vagues décoratives (carte « Effet de l’événement » et bandeau « À retenir »)
VAGUE_TV = ('<svg class="tvx-vague" viewBox="0 0 460 170" preserveAspectRatio="none">'
            '<path d="M160 170 C260 120 330 150 460 40 L460 170 Z" fill="#fff" opacity=".10"/>'
            '<path d="M240 170 C320 140 380 150 460 90 L460 170 Z" fill="#fff" opacity=".12"/>'
            '<path d="M120 170 C240 110 300 120 460 10" fill="none" stroke="#fff" stroke-opacity=".28" stroke-width="1.5"/></svg>')
VAGUE_BAS = ('<svg class="tvx-vague" viewBox="0 0 1870 104" preserveAspectRatio="none">'
             '<path d="M1500 104 C1640 80 1720 60 1870 0 L1870 104 Z" fill="#7D142F" opacity=".10"/>'
             '<path d="M1620 104 C1720 88 1790 70 1870 40 L1870 104 Z" fill="#7D142F" opacity=".14"/>'
             '<path d="M1420 104 C1600 70 1700 40 1870 -10" fill="none" stroke="#7D142F" stroke-opacity=".18" stroke-width="1.5"/></svg>')  # mêmes verts / bleus que les pastilles « Top entrées / Top sorties »


def html_tv_entete(maj: datetime, etat: tuple[str, str] | None = None) -> str:
    """Bandeau de l'écran TV, à la charte des autres pages ; « etat » = (libellé, couleur) de la fraîcheur des données."""
    libelle, coul = etat or ("En direct", VERT_OK)
    e = evenement_du_jour(maj.date())  # pastille seulement pendant l'événement
    return f"""
<div class="tvx-h">
  <div class="tvx-logo">{html_logo("clair")}</div><div class="tvx-sep"></div>
  <div class="tvx-t"><b>Fréquentation des gares</b><span>TER Dakar ↔ AIBD · l'essentiel en temps réel</span></div>
  <div class="tvx-live"><div class="tvx-live-l"><i style="background:{coul};box-shadow:0 0 0 4px {coul}29"></i>{esc(libelle)}</div>
    <div class="tvx-live-d">{CAL_TV}<span>{date_fr(maj)}</span></div></div>
  {f'<div class="tvx-joj">{esc(e.libelle)} · {statut_evt(e, maj.date())}</div>' if e else ""}
  <div class="tvx-clock"><b>{maj:%H:%M}</b><span>heure de mise à jour</span></div><div class="tvx-sep"></div>
  {banniere("banniere")}
</div>"""


def _tv_var(v: int | None, texte: str) -> str:
    if v is None:
        return f"<span>{texte}</span>"
    cls, fl = ("up", "↑") if v > 0 else (("down", "↓") if v < 0 else ("eq", "→"))
    return f'<span class="ch {cls}">{fl} {"+" if v > 0 else ("−" if v < 0 else "")}{abs(v)} %</span><span>{texte}</span>'


def _tv_spark(vals: list[float], coul: str, W: int = 132, H: int = 44, pic: bool = False) -> str:
    """Mini-courbe de tendance (aire dégradée), affichée à droite d'un indicateur ; pic=True écrit la valeur du pic."""
    if len(vals) < 2 or max(vals) <= 0:
        return ""
    m = max(vals)
    p = " ".join(f"{i * W / (len(vals) - 1):.1f},{H - 3 - v / m * (H - 8):.1f}" for i, v in enumerate(vals))
    etiq = ""
    if pic:
        i = vals.index(m)
        xp = i * W / (len(vals) - 1)
        etiq = (f'<circle cx="{xp:.1f}" cy="5" r="3" fill="{coul}"/>'
                f'<text x="{min(max(xp, 22), W - 22):.1f}" y="-4" text-anchor="middle" font-size="11" font-weight="600" fill="{coul}">{compact(m)}</text>')
    gid = "sp" + coul.lstrip("#")
    return (f'<svg class="tvx-sp" width="{W}" height="{H}" viewBox="0 0 {W} {H}"><defs><linearGradient id="{gid}" x1="0" y1="0" x2="0" y2="1">'
            f'<stop offset="0" stop-color="{coul}" stop-opacity=".28"/><stop offset="1" stop-color="{coul}" stop-opacity="0"/></linearGradient></defs>'
            f'<polygon points="0,{H} {p} {W},{H}" fill="url(#{gid})"/><polyline points="{p}" fill="none" stroke="{coul}" stroke-width="2.5" '
            f'stroke-linejoin="round" stroke-linecap="round"/>{etiq}</svg>')


def _tv_horaire(b: dict, G: list[str]) -> dict:
    """{heure : (entrées, sorties)} du jour, sur les gares G (même requête en cache que le graphique de prévision)."""
    df = d_horaire_recent(b["cle"], minuit(b["J"]), b["t_sup"])
    if df.empty:
        return {}
    d = df[df["gare"].isin(list(G))]
    if "jour" in d.columns:
        d = d[d["jour"] == b["J"]]
    out = {}
    for (h, s), v in d.groupby(["heure", "sens"])["nb"].sum().items():
        e, so = out.get(int(h), (0.0, 0.0))
        out[int(h)] = (e + float(v), so) if s == "E" else (e, so + float(v))
    return out


def _tv_anneau(p: float, coul: str, taille: int, txt: str, sous: str, fond: str = "#E6EEF7") -> str:
    c = 2 * math.pi * 40
    return (f'<svg class="anneau" width="{taille}" height="{taille}" viewBox="0 0 100 100"><circle cx="50" cy="50" r="40" fill="none" stroke="{fond}" stroke-width="10"/>'
            f'<circle cx="50" cy="50" r="40" fill="none" stroke="{coul}" stroke-width="10" stroke-linecap="round" stroke-dasharray="{c * max(0, min(p, 100)) / 100:.0f} {c:.0f}" transform="rotate(-90 50 50)"/>'
            f'<text x="50" y="54" text-anchor="middle" font-size="22" font-weight="600" fill="{coul}">{txt}</text>'
            f'<text x="50" y="69" text-anchor="middle" font-size="9.5" fill="#5B6E93">{sous}</text></svg>')


def html_tv_kpis(b: dict, G: list[str], a: dict | None) -> str:
    """Les 4 indicateurs : entrées, sorties, voyageurs de la dernière heure (entrées seules), effet de l'événement."""
    F = b["F"]
    jour, veille = F.get("jour", {}), F.get("veille", {})
    E, S = _somme(jour, G, "E"), _somme(jour, G, "S")
    vE, vS = _somme(veille, G, "E"), _somme(veille, G, "S")
    rythme = _somme(F.get("m60", {}), G, "E")
    habituel = semaine_habituelle(b, G)
    depuis = f"depuis {b['ouv']:02d}h00"
    hor = _tv_horaire(b, G)
    heures = sorted(h for h in hor if h >= b["ouv"])
    cumul = lambda k: [sum(hor[x][k] for x in heures[: i + 1]) for i in range(len(heures))]

    def tuile(ic, fond, coul, lib, prec, val, bas, spark="", fort=False):
        deco = VAGUE_TV if fort else ""
        return (f'<div class="tvx-carte tvx-kt{" fort" if fort else ""}" >{deco}'
                f'<div class="tvx-ic" style="background:{fond};color:{coul}">{ICO[ic]}</div>'
                f'<div class="tvx-kx"><div class="tvx-kl">{lib} <em>{prec}</em></div><div class="tvx-kv n">{val}</div>'
                f'<div class="tvx-kd">{bas}</div></div>{spark}</div>')

    hier = lambda v, ref: _tv_var(pct(v, ref), "vs hier à la même heure") if ref > 0 else "<span>pas de données hier à cette heure</span>"
    tuiles = [
        tuile("entree", "#D9F5EA", "#12B97A", "Entrées", depuis, f'<span style="color:{ROUGE}">{nb(E)}</span>', hier(E, vE),
              _tv_spark([0.0] + cumul(0), "#12B97A")),
        tuile("sortie", "#E3F0FE", "#0A6CF5", "Sorties", depuis, f'<span style="color:{ROUGE}">{nb(S)}</span>', hier(S, vS),
              _tv_spark([0.0] + cumul(1), "#0A6CF5")),
        tuile("groupe", "#E3F0FE", "#0A66F0", "Voyageurs", "dernière heure reçue", nb(rythme),
              _tv_var(pct(rythme, habituel), "vs semaine habituelle") if habituel else "<span>pas de référence habituelle</span>",
              _tv_spark([hor[h][0] for h in heures] + [rythme], "#0A66F0", pic=True))]
    Ej = a["E"] if a else None
    if Ej and a["en_cours"] and Ej["vs_normal"] is not None:
        v = Ej["vs_normal"]
        tuiles.append(tuile(a["e"].icone, "", "", f"Effet {a['e'].court}", f"depuis le {a['e'].debut:%d/%m}", f"{'+' if v > 0 else ('−' if v < 0 else '')}{abs(v)} %",
                            f"<span>{nb(Ej['R'])} voyageurs · vs période normale</span>", fort=True))
    else:  # hors événement (ou sans référence) : le dernier lot reçu
        e30, s30 = _somme(F.get("m30", {}), G, "E"), _somme(F.get("m30", {}), G, "S")
        tuiles.append(tuile("horloge", "", "", "Dernier lot reçu", "30 min", f"{nb(e30)}<u>entrées</u>",
                            f"<span>{nb(s30)} sorties · jusqu'à {hh(b['t_ref'])}</span>", fort=True))
    return '<div class="tvx-k">' + "".join(tuiles) + "</div>"


def html_tv_gares(b: dict, G: list[str]) -> str:
    """Bloc « Gares les plus affluentes » (dernier lot de 30 min) : même présentation que la page Fréquentation, en grand."""
    def carte(s: str) -> str:
        entree = s == "E"
        coul, fort = (TV_ENTREE, ROUGE) if entree else (TV_SORTIE, TV_SORTIE)
        tag = f'<span class="tvx-tag" style="background:{coul}">{ICO["entree" if entree else "sortie"]}{"TOP ENTRÉES" if entree else "TOP SORTIES"}</span>'
        x = gare_affluente(b, G, s, 5)
        if x is None:
            return f'<div class="tvx-ac"><div class="tvx-ah">{tag}</div><div class="tvx-vide">Aucune validation dans le dernier lot</div></div>'
        t = x["tend"]
        var = "" if t is None else f'<em class="{"up" if t > 0 else ("down" if t < 0 else "eq")}">{"↗" if t > 0 else ("↘" if t < 0 else "→")} {"+" if t > 0 else ""}{t} %</em>'
        barre = "#168C68" if entree else "#287BC1"
        lignes = "".join(f'<div class="tvx-al"><i>{k + 2}</i><span>{esc(g)}</span><div><u style="width:{v / x["val"] * 100:.0f}%;background:{barre}"></u></div>'
                         f'<b class="n">{nb(v)}</b></div>' for k, (g, v, _) in enumerate(x["autres"]))
        return f"""
<div class="tvx-ac"><div class="tvx-ah">{tag}{var}</div>
  <div class="tvx-at"><div style="min-width:0"><div class="tvx-ag"><i style="background:{fort}">1</i><span>{esc(x["gare"])}</span></div>
    <div class="tvx-an"><b class="n" style="color:{"#0B1F55" if entree else fort}">{nb(x["val"])}</b><span>voyageurs<br>{"entrants" if entree else "sortants"}</span></div></div>
    {_tv_anneau(x["part"], fort, 100, f"{round(x['part'])} %", "du flux")}</div>
  <div class="tvx-als">{lignes}</div><div class="tvx-ap">{ICO["horloge"]}Pic du jour : <b class="n">{x["pic"]}</b></div></div>"""

    return (f'<div class="tvx-bloc">{_img_tag("train_illustration.png", "tvx-deco")}<div class="tvx-bt"><span class="ic">{ICO["train"]}</span>'
            f'<div><b>GARES LES PLUS AFFLUENTES</b><span>Entrées / Sorties — dernier lot reçu (30 min) · jusqu\'à {hh(b["t_ref"])}</span></div></div>'
            f'<div class="tvx-bg">{carte("E")}{carte("S")}</div></div>')


def html_tv_cumul(b: dict, G: list[str]) -> str:
    """Top 5 du cumul du jour : un classement en entrées, un en sorties, chacun trié par son propre nombre."""
    jour = b["F"].get("jour", {})

    def classement(s: str, lib: str, coul: str, ic: str) -> str:
        vals = {g: _somme(jour, [g], s) for g in G}
        total = sum(vals.values()) or 1
        top = [g for g in sorted(G, key=vals.get, reverse=True)[:5] if vals[g] > 0]
        mx = vals[top[0]] if top else 1
        return f'<div class="tvx-cu-t" style="color:{coul}">{ICO[ic]}{lib}</div>' + ("".join(
            f'<div class="tvx-cu"><i style="background:{coul if k == 0 else "#EEF2F8"};color:{"#fff" if k == 0 else "#22396E"}">{k + 1}</i>'
            f'<span>{esc(g)}</span><b class="n">{nb(vals[g])}</b><small>{round(vals[g] / total * 100)} %</small>'
            f'<div><u style="width:{vals[g] / mx * 100:.0f}%;background:{coul}"></u></div></div>' for k, g in enumerate(top))
            or '<div class="tvx-vide">Aucune validation aujourd\'hui</div>')

    return (f'<div class="tvx-carte tvx-cum"><div class="tvx-ct">Top 5 du jour<small>cumul depuis {b["ouv"]:02d}h00</small></div>'
            f'{classement("E", "Entrées", TV_ENTREE, "entree")}{classement("S", "Sorties", TV_SORTIE, "sortie")}</div>')


def html_tv_evolution(b: dict, G: list[str], a: dict | None) -> str:
    """Évolution cumulée de la fréquentation (entrées).
    Pendant un événement : le cumul depuis son début (même graphique que la page Fréquentation).
    En dehors : le cumul d'aujourd'hui puis sa projection sur les 24 prochaines heures (table des prévisions)."""
    if a and a["en_cours"]:
        E = a["E"]
        vs = E["vs_normal"]
        tuiles = [
            ("Cumul depuis le " + f"{a['e'].debut:%d/%m}", nb(E["R"]), f"{'+' if (vs or 0) > 0 else ''}{vs} % vs période normale" if vs is not None else "entrées"),
            (f"Écart vs {a['annee_n1']}", (f"{'+' if E['ecart_n1'] >= 0 else '−'}{compact(abs(E['ecart_n1']))}" if E["ecart_n1"] is not None else "—"),
             f"voyageurs ({'+' if (E['vs_n1'] or 0) > 0 else ''}{E['vs_n1']} %)" if E["ecart_n1"] is not None else f"pas de données {a['annee_n1']}"),
            ("Projection fin de l’événement", compact(E["projection"]) if E["projection"] else "—", "réel + prévisions")]
        corps = (svg_cumul(a, W=470, H=290, valeur_jour=True) + legende_cumul(a))
        sous = f"{a['e'].court} · entrées depuis le {a['e'].debut:%d/%m}"
    else:
        corps, tuiles = _tv_cumul_24h(b, G)
        sous = "aujourd'hui + 24 h"
    t_html = "".join(f'<div><small>{esc(l)}</small><b class="n">{v}</b><span>{esc(s)}</span></div>' for l, v, s in tuiles)
    return f"""
<div class="tvx-carte tvx-cb"><div class="tvx-ct">Évolution cumulée de la fréquentation<small>{sous}</small></div>
  <div class="tvx-gr">{corps}</div>
  <div class="tvx-pv">{t_html}</div>
</div>"""


def _tv_cumul_24h(b: dict, G: list[str]) -> tuple[str, list]:
    """Hors événement : cumul des entrées du jour (réel, heure par heure) puis projection des 24 prochaines heures,
    comparés au même jour de la semaine un an plus tôt (N-1, 364 jours)."""
    t_ref, J = b["t_ref"], b["J"]
    ouv = b["ouv"]
    h0 = t_ref.replace(minute=0, second=0, microsecond=0)
    base = minuit(J) + timedelta(hours=ouv)
    hor = _tv_horaire(b, G)
    E_now = _somme(b["F"].get("jour", {}), G, "E")
    # réel : cumul à la fin de chaque heure terminée, puis la valeur à l'instant du dernier lot
    reel, s = [(0.0, 0.0)], 0.0
    for h in range(ouv, h0.hour if h0.date() == J else 24):
        s += hor.get(h, (0.0, 0.0))[0]
        reel.append((h + 1 - ouv, s))
    x_now = (t_ref - base).total_seconds() / 3600
    reel.append((x_now, E_now))
    # projection : prévisions des 24 heures suivantes (l'heure en cours au prorata de ce qu'il en reste)
    P = previsions_par_heure(b, G)
    proj, s, fin_jour, total24 = [(x_now, E_now)], E_now, None, 0.0
    if P:
        reste = 1 - (t_ref - h0).total_seconds() / 3600
        for k in range(0, 25):
            h = h0 + timedelta(hours=k)
            v = P.get(h, (0.0,))[0] * (reste if k == 0 else 1)
            if k == 24:
                v *= 1 - reste  # 24 h pile après l'instant présent
            s += v
            total24 += v
            proj.append(((h + timedelta(hours=1) - base).total_seconds() / 3600 if k < 24 else x_now + 24, s))
            if fin_jour is None and (h + timedelta(hours=1)).hour == (b["ferm"] % 24 or 24) % 24 and (h + timedelta(hours=1)).date() == J + timedelta(days=b["ferm"] >= 24):
                fin_jour = s
    x_max = x_now + 24 if P else max(x_now, b["ferm"] - ouv)
    # Année N-1 : même jour de la semaine un an plus tôt (364 jours), cumulé sur la même plage d'heures
    J1 = J - ALIGN_N1
    an1 = J1.year
    n1h: dict = {}
    try:
        df1 = d_horaire_historique(b["cle"], minuit(J1), minuit(J1 + timedelta(days=2)))
        if not df1.empty:
            d1 = df1[(df1["sens"] == "E") & df1["gare"].isin(list(G))]
            jour1 = d1["jour"] if "jour" in d1.columns else pd.Series([J1] * len(d1), index=d1.index)
            for (j, h), v in d1.groupby([jour1, d1["heure"]])["nb"].sum().items():
                n1h[(pd.Timestamp(j).date(), int(h))] = float(v)
    except ErreurDonnees as e:
        JOURNAL.warning("Écran TV : comparaison %s non affichée (%s)", an1, e.titre)
    n1, s1 = [], 0.0
    if n1h and sum(n1h.values()) > 0:
        n1.append((0.0, 0.0))
        for k in range(0, int(math.ceil(x_max))):
            hd = base + timedelta(hours=k)
            s1 += n1h.get((hd.date() - ALIGN_N1, hd.hour), 0.0) * min(1.0, x_max - k)
            n1.append((min(k + 1.0, x_max), s1))
    def n1_a(x: float) -> float | None:  # cumul N-1 à l'abscisse x (interpolation linéaire)
        if not n1:
            return None
        for (xa, va), (xb, vb) in zip(n1, n1[1:]):
            if xa <= x <= xb:
                return va + (vb - va) * ((x - xa) / (xb - xa) if xb > xa else 0)
        return n1[-1][1]
    vmax = max([v for _, v in reel + proj + n1] + [1])
    pas = graduation(vmax * 1.15, 4)
    ymax = pas * 4
    W, H, g0, d0, t0, b0 = 470, 290, 46, 16, 30, 26
    X = lambda x: g0 + x / x_max * (W - g0 - d0)
    Y = lambda v: H - b0 - v / ymax * (H - t0 - b0)
    ligne = lambda ps: " ".join(f"{X(x):.1f},{Y(v):.1f}" for x, v in ps)
    svg = "".join(f'<line x1="{g0}" x2="{W - d0}" y1="{Y(i * pas):.1f}" y2="{Y(i * pas):.1f}" stroke="#E9EFF7"/>'
                  f'<text x="{g0 - 7}" y="{Y(i * pas) + 4:.1f}" text-anchor="end">{compact(i * pas) if i else 0}</text>' for i in range(5))
    for k in range(0, int(x_max) + 1, 6):  # repères toutes les 6 heures ; minuit marqué
        hd = base + timedelta(hours=k)
        svg += f'<text x="{X(k):.1f}" y="{H - 6}" text-anchor="middle">{"minuit" if hd.hour == 0 else f"{hd.hour:02d}h"}</text>'
    xm0 = (minuit(J) + timedelta(days=1) - base).total_seconds() / 3600
    if 0 < xm0 < x_max:
        svg += f'<line x1="{X(xm0):.1f}" x2="{X(xm0):.1f}" y1="{t0}" y2="{H - b0}" stroke="#C9D6E8" stroke-dasharray="2 4"/>'
    if n1:
        svg += f'<polyline points="{ligne(n1)}" fill="none" stroke="#9AABC6" stroke-width="2.2" stroke-dasharray="5 4"/>'
        svg += (f'<text x="{X(x_max) - 2:.1f}" y="{Y(n1[-1][1]) + 16:.1f}" text-anchor="end" fill="#7F93B3" font-weight="600" '
                f'font-size="11.5" stroke="#fff" stroke-width="4" paint-order="stroke">{an1} · {compact(n1[-1][1])}</text>')
    svg += f'<polygon points="{X(0):.1f},{Y(0):.1f} {ligne(reel)} {X(x_now):.1f},{Y(0):.1f}" fill="{ROUGE}" opacity=".08"/>'
    svg += f'<polyline points="{ligne(reel)}" fill="none" stroke="{ROUGE}" stroke-width="3" stroke-linejoin="round"/>'
    if len(proj) > 1:
        svg += f'<polyline points="{ligne(proj)}" fill="none" stroke="{ROUGE}" stroke-width="2.6" stroke-dasharray="7 5" stroke-linejoin="round"/>'
    # valeurs écrites en clair (écran TV) : maintenant, fin de service, + 24 h
    def etiquette(x, v, txt, fond, dy=-16, ancre="middle"):
        lw = len(txt) * 6.6 + 14
        bx = {"middle": X(x) - lw / 2, "end": X(x) - lw, "start": X(x)}[ancre]
        bx = min(max(bx, g0), W - d0 - lw)
        return (f'<circle cx="{X(x):.1f}" cy="{Y(v):.1f}" r="4.5" fill="{fond}" stroke="#fff" stroke-width="2"/>'
                f'<rect x="{bx:.1f}" y="{Y(v) + dy - 14:.1f}" width="{lw:.0f}" height="20" rx="5" fill="{fond}"/>'
                f'<text x="{bx + lw / 2:.1f}" y="{Y(v) + dy:.1f}" text-anchor="middle" fill="#fff" font-size="11.5" font-weight="600">{txt}</text>')
    svg += (f'<line x1="{X(x_now):.1f}" x2="{X(x_now):.1f}" y1="{t0 - 6}" y2="{H - b0}" stroke="{ROUGE}" stroke-width="1.4"/>'
            + etiquette(x_now, E_now, f"Maintenant · {compact(E_now)}", ROUGE))
    if P:
        svg += etiquette(x_max, proj[-1][1], f"+24 h · {compact(proj[-1][1])}", "#0B1F55", ancre="end")
    for x, v in reel[1:-1]:
        hd = base + timedelta(hours=x)
        svg += survol(X(x), (W - g0 - d0) / x_max / 2, t0, H - b0, W, f"Aujourd'hui {hd.hour:02d}h · cumul",
                      [(ROUGE, "Réel", nb(v)), ("#9AABC6", str(an1), nb(n1_a(x)) if n1 else None)])
    for x, v in proj[1:]:
        hd = base + timedelta(hours=x)
        svg += survol(X(x), (W - g0 - d0) / x_max / 2, t0, H - b0, W,
                      f"{'Demain' if hd.date() > J else 'Aujourd’hui'} {hd.hour:02d}h · cumul",
                      [(ROUGE, "Projeté", nb(v)), ("#9AABC6", str(an1), nb(n1_a(x)) if n1 else None)])
    svg = (f'<svg class="tb-svg" viewBox="0 0 {W} {H}" font-size="10.5" fill="#4A5F86" font-family="Plus Jakarta Sans, sans-serif" '
           f'role="img" aria-label="Cumul des entrées du jour et projection sur 24 heures">{svg}</svg>'
           f'<div class="tb-jl"><span><i style="background:{ROUGE}"></i>Réel du jour</span>'
           + (f'<span><i style="background:{ROUGE};opacity:.5"></i>Projection (prévisions) en pointillés</span>' if P else "")
           + (f'<span><i style="background:#9AABC6"></i>Même jour {an1} <em>(même jour de semaine)</em></span>' if n1 else "") + "</div>")
    def vs1(v, ref):  # « +12 % vs 2025 »
        if v is None or not ref:
            return None
        e = pct(v, ref)
        return f"{'+' if e > 0 else ('−' if e < 0 else '')}{abs(e)} % vs {an1}"
    r_now = n1_a(x_now)
    x_fin = (minuit(J) + timedelta(hours=b["ferm"]) - base).total_seconds() / 3600
    r_fin = n1_a(min(x_fin, x_max)) if n1 else None
    r_24 = (n1_a(x_max) - r_now) if n1 and r_now is not None else None
    tuiles = [("Entrées aujourd'hui", nb(E_now), vs1(E_now, r_now) or f"jusqu'à {hh(t_ref)}"),
              ("Projection fin de journée", nb(fin_jour) if fin_jour is not None else "—",
               (vs1(fin_jour, r_fin) or "réel + prévisions") if fin_jour is not None else "pas de prévision"),
              ("Entrées prévues sur 24 h", nb(total24) if P else "—", (vs1(total24, r_24) or "prévisions") if P else "pas de prévision")]
    return svg, tuiles


def html_tv_retenir(b: dict, G: list[str], a: dict | None) -> str:
    """Bandeau « À retenir » : jusqu'à 3 faits calculés. Pendant un événement : plus forte hausse, tronçon le plus chargé,
    projection (sinon écart avec l'an dernier). En dehors : tronçon le plus chargé, 1re gare du jour, heure de pointe."""
    faits = []
    jeux = bool(a and a["en_cours"])  # en dehors d'un événement, aucun fait d'événement
    if jeux and a.get("hausses") and a["hausses"][0][1] > 0:
        g, p, _ = a["hausses"][0]
        faits.append(("courbe", "#E3F6EE", "#12915F", f'<b class="n up">+{p} %</b>', g, f"plus forte hausse ({a['e'].court})"))
    try:  # tronçon le plus chargé : facultatif (pas d'erreur affichée si les horaires GTFS sont indisponibles)
        d = charger_donnees()
        ch = charge_reseau(d["maj"], b if REEL else None, d)
        segs = ([(f"{NOMS[i]} → {NOMS[i + 1]}", ch["pct_a"][i]) for i in range(len(NOMS) - 1)]
                + [(f"{NOMS[i + 1]} → {NOMS[i]}", ch["pct_r"][i]) for i in range(len(NOMS) - 1)])
        nom, p = max(segs, key=lambda x: x[1])
        if p > 0:
            faits.append(("reseau", "#FDF1E3", "#C2570C", f'<b class="n" style="color:{niveau(p)}">{round(p)} %</b>', nom, "tronçon le plus chargé"))
    except ErreurDonnees as e:
        JOURNAL.warning("Écran TV : tronçon le plus chargé non affiché (%s)", e.titre)
    if jeux and a["E"]["projection"]:
        E = a["E"]
        vs = f"{'+' if pct(E['projection'], E['normal_total']) > 0 else ''}{pct(E['projection'], E['normal_total'])} % vs période normale" if E["normal_total"] else "entrées sur la période"
        faits.append((a["e"].icone, "#F6E5EA", ROUGE, f'<b class="n">{compact(E["projection"])}</b>', "Projection fin de l’événement", vs))
    if jeux and a["E"]["ecart_n1"] is not None and len(faits) < 3:
        e = a["E"]["ecart_n1"]
        faits.append(("groupe", "#E3F0FE", "#0A66F0", f'<b class="n {"up" if e >= 0 else "down"}">{"+" if e >= 0 else "−"}{compact(abs(e))}</b>', f"Voyageurs vs {a['annee_n1']}", "même période, à date"))
    if len(faits) < 3:
        jour = b["F"].get("jour", {})
        vals = {g: _somme(jour, [g], "E") for g in G}
        if vals and max(vals.values()) > 0:
            g = max(vals, key=vals.get)
            faits.append(("epingle", "#F6E5EA", ROUGE, f'<b class="n">{nb(vals[g])}</b>', g, "1re gare du jour (entrées)"))
    if len(faits) < 3:  # heure de pointe du jour (entrées)
        hor = _tv_horaire(b, G)
        if hor and max(v[0] for v in hor.values()) > 0:
            hp = max(hor, key=lambda h: hor[h][0])
            faits.append(("horloge", "#E3F0FE", "#0A66F0", f'<b class="n">{nb(hor[hp][0])}</b>', f"Pointe à {hp:02d}h", "entrées sur l'heure"))
    if not faits:
        faits.append(("info", "#EEF2F8", "#4A5F86", '<b class="n">—</b>', "Pas encore de fait marquant", "en attente de validations"))
    return ('<div class="tvx-carte tvx-r">' + VAGUE_BAS + '<div class="tvx-et"><small>› À RETENIR</small><b>Faits du jour</b></div>' + "".join(
        f'<div class="tvx-f"><span class="ic" style="background:{fond};color:{coul}">{ICO[ic]}</span>{v}<span><strong>{esc(t)}</strong>{esc(s)}</span></div>'
        for ic, fond, coul, v, t, s in faits[:3]) + "</div>")


# ═══════════════════════════════ Comparaison des événements ═══════════════════════════════
# Couleurs : palette catégorielle validée (ordre fixe, distinguable par les daltoniens) ; chaque événement garde la sienne
# tant qu'il reste choisi. Texte posé sur une couleur : blanc ou bleu nuit, celui qui contraste le plus.
COULEURS_CMP = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17")
TEXTE_SUR = {"#257de0": "#FFFFFF", "#008a17": "#FFFFFF"}  # les autres : bleu nuit
CMP_MAX, CMP_DEFAUT = 6, 4  # événements comparés au plus / choisis à l'ouverture (les plus récents)
DEBUT_JOURNEE = 5  # « jour moyen » de 05h à 05h le lendemain : la nuit d'un événement compte avec sa soirée
HEURES_CMP = list(range(DEBUT_JOURNEE, 24)) + list(range(0, DEBUT_JOURNEE))


def dates_evt(e: Evenement) -> str:
    """« sam. 05/12/2026 » (un jour) ou « 31/10 → 13/11/2026 »."""
    if e.debut == e.fin:
        return f"{JOURS[e.debut.weekday()].lower()} {e.debut:%d/%m/%Y}"
    return f"{e.debut:%d/%m} → {e.fin:%d/%m/%Y}" if e.debut.year == e.fin.year else f"{e.debut:%d/%m/%Y} → {e.fin:%d/%m/%Y}"


def dates_nav(e: Evenement) -> str:
    """Dates courtes sous le nom d'un onglet d'événement terminé : « 31/10 → 13/11 », « sam. 05/12 »."""
    return f"{JOURS[e.debut.weekday()].lower()} {e.debut:%d/%m}" if e.debut == e.fin else f"{e.debut:%d/%m} → {e.fin:%d/%m}"


def evenements_comparables(J: date) -> list:
    """Événements commencés (en cours ou terminés), du plus récent au plus ancien."""
    return sorted((e for e in evenements_historique() if e.debut <= J), key=lambda e: (e.debut, e.fin), reverse=True)


def couleurs_cmp(codes: list[str]) -> dict:
    """Couleur de chaque événement choisi : gardée tant qu'il reste choisi ; un nouveau prend la première libre."""
    garde = {c: k for c, k in ss.get("_cmp_couleurs", {}).items() if c in codes and 0 <= k < len(COULEURS_CMP)}
    libres = [k for k in range(len(COULEURS_CMP)) if k not in garde.values()]
    for c in codes:
        if c not in garde and libres:
            garde[c] = libres.pop(0)
    ss["_cmp_couleurs"] = garde
    return {c: COULEURS_CMP[k] for c, k in garde.items()}


def _par_journee(df: pd.DataFrame, G: list[str], sens: str) -> dict:
    """{(journée de service, heure) : validations} ; une journée va de 05h à 05h le lendemain."""
    if df.empty:
        return {}
    d = df[df["gare"].isin(list(G)) & (df["sens"] == sens)]
    out: dict = {}
    for (j, h), v in d.groupby(["jour", "heure"])["nb"].sum().items():
        h = int(h)
        cle = (j - timedelta(days=1) if h < DEBUT_JOURNEE else j, h)
        out[cle] = out.get(cle, 0.0) + float(v)
    return out


def cmp_evenement(b: dict, G: list[str], e: Evenement, sens: str) -> dict:
    """Chiffres d'un événement pour la page Comparaison : les mêmes que sa page (normale, à date), plus son jour moyen
    heure par heure. Seules les journées terminées font les courbes ; le total et l'écart comptent aujourd'hui à date."""
    a = evt_analyse(b, G, e)
    X, J, un = a[sens], b["J"], timedelta(days=1)
    faits = [j for j in a["jours"] if j < J]
    reel = [X["reel"].get(j, 0.0) for j in faits]
    norm = [X["normal"][j] for j in faits]
    ecarts = [pct(r, n) if (n and r) else None for r, n in zip(reel, norm)]
    k = max(range(len(faits)), key=lambda i: reel[i]) if faits else None
    he = _vide_h()
    if faits:
        debut_h = minuit(e.debut) + timedelta(hours=DEBUT_JOURNEE)
        fin_h = min(b["t_sup"], minuit(e.fin + un) + timedelta(hours=DEBUT_JOURNEE))
        he = (d_horaire_historique if J > e.fin + un else d_horaire_recent)(b["cle"], debut_h, fin_h)
    pe, pn = _par_journee(he, G, sens), _par_journee(a["_hn"], G, sens)
    ref = sorted({j for j, _ in pn})[:-1]  # la dernière journée de référence n'a pas sa nuit (après minuit)
    n_f = len(faits)

    def normal_h(js: int, h: int) -> float:
        vals = [pn.get((r, h), 0.0) for r in ref if r.weekday() == js]
        return sum(vals) / len(vals) if vals else 0.0

    prof = {h: sum(pe.get((j, h), 0.0) for j in faits) / n_f if n_f else 0.0 for h in HEURES_CMP}
    prof_n = {h: sum(normal_h(j.weekday(), h) for j in faits) / n_f if n_f else 0.0 for h in HEURES_CMP}
    hausse_h = max(HEURES_CMP, key=lambda h: prof[h] - prof_n[h]) if n_f and any(prof.values()) else None
    return dict(e=e, faits=faits, reel=reel, norm=norm, ecarts=ecarts, R=X["R"], vs=X["vs_normal"],
                moy=sum(reel) / n_f if n_f else None, record=(faits[k], reel[k]) if k is not None else None,
                prof=prof, prof_n=prof_n, hausse_h=hausse_h, en_cours=a["en_cours"], n_f=n_f)


def _signe(v) -> str:
    return "—" if v is None else f'{"+" if v > 0 else ("−" if v < 0 else "")}{abs(v)} %'


def _texte_halo(x: float, y: float, contenu: str, ancre: str = "start", taille: float = 11.5, gras: bool = False) -> str:
    """Texte lisible même posé sur une courbe : un liseré blanc dessous."""
    poids = ' font-weight="700"' if gras else ""
    return (f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="{ancre}" font-size="{taille}"{poids} '
            f'fill="#0B1F55" stroke="#fff" stroke-width="3.5" stroke-linejoin="round" paint-order="stroke">{contenu}</text>')


def _ecarter(places: list[list], ecart: float, haut: float, bas: float) -> None:
    """Étiquettes [y, hauteur, …] triées de haut en bas : chacune descend juste assez pour ne pas toucher la précédente,
    puis le groupe remonte s'il dépasse le bas du graphique."""
    places.sort(key=lambda p: p[0])
    for i in range(1, len(places)):
        places[i][0] = max(places[i][0], places[i - 1][0] + places[i - 1][1] + ecart)
    trop = places[-1][0] + places[-1][1] - bas if places else 0
    if trop > 0:
        for p in places:
            p[0] -= trop
    for i in range(len(places)):
        places[i][0] = max(places[i][0], haut if i == 0 else places[i - 1][0] + places[i - 1][1] + ecart)


def svg_cmp_jours(series: list[dict], vue: str, W: int = 740, H: int = 320) -> str:
    """Jour après jour, J1 = premier jour de chaque événement : écart à la normale (%) ou voyageurs.
    series = [{"nom", "c", "vals" (une valeur ou None par journée terminée), "en_cours"}]."""
    n = max([len(s["vals"]) for s in series] + [1])
    vals = [v for s in series for v in s["vals"] if v is not None]
    if not vals:
        return '<div class="tb-vide">Aucune journée terminée à comparer pour l’instant.</div>'
    ecart = vue == "ecart"
    lo, hi = (min(0, min(vals)), max(0, max(vals))) if ecart else (0, max(vals))
    pas = graduation(max(hi - lo, 1) * 1.12 if ecart else hi * 1.12, 4)
    lo_t = math.floor(lo / pas) * pas if lo < 0 else 0
    hi_t = max(math.ceil(hi / pas) * pas, lo_t + pas)
    if hi_t - hi < pas * .08:
        hi_t += pas
    g0, d0, t0, b0 = 54, 150, 14, 30
    X = lambda i: g0 + (i * (W - g0 - d0) / (n - 1) if n > 1 else (W - g0 - d0) / 2)
    Y = lambda v: t0 + (hi_t - v) / (hi_t - lo_t) * (H - t0 - b0)
    s = []
    v_ = lo_t
    while v_ <= hi_t + 1e-9:
        lib = (f'{"+" if v_ > 0 else ""}{v_:g} %' if ecart else (compact(v_) if v_ else "0"))
        zero = ecart and abs(v_) < 1e-9
        trait = ' stroke="#9AA8C2" stroke-dasharray="6 4" stroke-width="1.4"' if zero else ' stroke="#E9EFF7"'
        s.append(f'<line x1="{g0}" x2="{W - d0 + 6}" y1="{Y(v_):.1f}" y2="{Y(v_):.1f}"{trait}/>'
                 f'<text x="{g0 - 8}" y="{Y(v_) + 4:.1f}" text-anchor="end">{lib}</text>')
        v_ += pas
    if ecart and lo_t <= 0 <= hi_t:
        s.append(f'<text x="{g0 + 4}" y="{Y(0) - 5:.1f}" font-size="10" fill="#5B6E93">normale</text>')
    pas_x = 1 if n <= 10 else (2 if n <= 20 else 5)
    s += [f'<text x="{X(i):.1f}" y="{H - 9}" text-anchor="middle">J{i + 1}</text>' for i in range(0, n, pas_x)]
    places = []
    for se in series:
        pts = [(X(i), Y(v)) for i, v in enumerate(se["vals"]) if v is not None]
        if not pts:
            continue
        segs, cur = [], []
        for i, v in enumerate(se["vals"]):
            if v is None:
                if len(cur) > 1:
                    segs.append(cur)
                cur = []
            else:
                cur.append((X(i), Y(v)))
        if len(cur) > 1:
            segs.append(cur)
        s += [f'<path d="M{" L".join(f"{x:.1f},{y:.1f}" for x, y in sg)}" fill="none" stroke="{se["c"]}" stroke-width="2.2" '
              f'stroke-linejoin="round" stroke-linecap="round"/>' for sg in segs]
        i_der = max(i for i, v in enumerate(se["vals"]) if v is not None)
        xd, yd = X(i_der), Y(se["vals"][i_der])
        creux = se["en_cours"]
        s.append(f'<circle cx="{xd:.1f}" cy="{yd:.1f}" r="{5 if len(pts) == 1 else 4.5}" fill="{"#fff" if creux else se["c"]}" '
                 f'stroke="{se["c"] if creux else "#fff"}" stroke-width="2"/>')
        valeur = _signe(se["vals"][i_der]) if ecart else nb(se["vals"][i_der])
        lignes = ([esc(se["court"]), f'{valeur} · J{i_der + 1}{" (en cours)" if creux else ""}'] if len(pts) > 1
                  else [f'{esc(se["court"])} · {valeur}'])
        larg = max(len(l) for l in lignes) * 6.6
        droite = xd + 10 + larg <= W - 4
        places.append([yd - 7 * len(lignes) + 4, 14 * len(lignes), xd + 10 if droite else xd - 10, droite, lignes, larg])
    # étiquettes qui se recouvrent en largeur : écartées en hauteur
    groupes: list[list] = []
    for p in sorted(places, key=lambda p: p[2]):
        g = next((g for g in groupes if any(abs(q[2] - p[2]) < max(q[5], p[5]) for q in g)), None)
        (g.append(p) if g else groupes.append([p]))
    for g in groupes:
        _ecarter(g, 3, t0, H - b0)
        for y, h, x, droite, lignes, _ in g:
            for k, l in enumerate(lignes):
                s.append(_texte_halo(x, y + 11 + 14 * k, l, "start" if droite else "end", 11.5 if k == 0 else 11, gras=k == 0))
    # survol : la valeur de chaque événement, jour par jour
    demi = (W - g0 - d0) / max(n - 1, 1) / 2 if n > 1 else 30
    for i in range(n):
        lg = [(se["c"], se["court"], (_signe(se["vals"][i]) if ecart else nb(se["vals"][i])))
              for se in series if i < len(se["vals"]) and se["vals"][i] is not None]
        if lg:
            s.append(survol(X(i), demi, t0, H - b0, W, f"Jour {i + 1}", lg))
    return (f'<svg class="tb-svg" viewBox="0 0 {W} {H}" font-size="10.5" fill="#4A5F86" font-family="Plus Jakarta Sans, sans-serif" '
            f'role="img" aria-label="Comparaison jour après jour">{"".join(s)}</svg>')


def svg_cmp_barres(series: list[dict], vue: str, W: int = 360) -> str:
    """Une barre par événement, de la plus forte à la plus faible : hausse sur tout l'événement (%) ou voyageurs par jour.
    La valeur est écrite dans la barre (ou juste après si la barre est trop courte)."""
    ecart = vue == "ecart"
    lignes = [s for s in series if s["v"] is not None]
    if not lignes:
        return '<div class="tb-vide">Pas encore de valeur à comparer.</div>'
    lignes.sort(key=lambda s: -s["v"])
    lo, hi = min(0, min(s["v"] for s in lignes)), max(0, max(s["v"] for s in lignes))
    g0, d0, pas_y = 2, 70, 50
    H = pas_y * len(lignes) + 6
    X = lambda v: g0 + (v - lo) / ((hi - lo) or 1) * (W - g0 - d0)
    x0 = X(0)
    out = []
    for k, se in enumerate(lignes):
        y = 6 + k * pas_y
        xa, xb = sorted((x0, X(se["v"])))
        larg = max(xb - xa, 3)
        out.append(f'<text x="{g0}" y="{y + 11}" font-size="12" font-weight="700" fill="#0B1F55">{esc(se["nom"])}</text>')
        r = min(4, larg / 2)
        if se["v"] >= 0:
            d = f'M{xa:.1f},{y + 18} h{larg - r:.1f} a{r},{r} 0 0 1 {r},{r} v{20 - 2 * r} a{r},{r} 0 0 1 -{r},{r} h-{larg - r:.1f} z'
        else:
            d = f'M{xb:.1f},{y + 18} h-{larg - r:.1f} a{r},{r} 0 0 0 -{r},{r} v{20 - 2 * r} a{r},{r} 0 0 0 {r},{r} h{larg - r:.1f} z'
        out.append(f'<path d="{d}" fill="{se["c"]}"/>')
        txt = _signe(se["v"]) if ecart else nb(se["v"])
        place = len(txt) * 7.4 + 14
        if larg >= place:
            tx = (xb - 8) if se["v"] >= 0 else (xa + 8)
            out.append(f'<text x="{tx:.1f}" y="{y + 33}" font-size="12.5" font-weight="800" text-anchor="{"end" if se["v"] >= 0 else "start"}" '
                       f'fill="{TEXTE_SUR.get(se["c"], "#0B1F55")}">{txt}</text>')
            apres = xb + 8 if se["v"] >= 0 else xa - 8
        else:
            apres_txt = xb + 6 if se["v"] >= 0 else xa - 6
            out.append(f'<text x="{apres_txt:.1f}" y="{y + 33}" font-size="12.5" font-weight="800" text-anchor="{"start" if se["v"] >= 0 else "end"}" '
                       f'fill="#0B1F55">{txt}</text>')
            apres = apres_txt + (place if se["v"] >= 0 else -place)
        if se.get("note"):
            out.append(f'<text x="{apres:.1f}" y="{y + 33}" font-size="10.5" fill="#5B6E93" text-anchor="{"start" if se["v"] >= 0 else "end"}">'
                       f'{esc(se["note"])}</text>')
    if lo < 0:
        out.append(f'<line x1="{x0:.1f}" x2="{x0:.1f}" y1="20" y2="{H}" stroke="#9AA8C2" stroke-dasharray="3 3"/>')
    return (f'<svg class="tb-svg" viewBox="0 0 {W} {H}" font-family="Plus Jakarta Sans, sans-serif" role="img" '
            f'aria-label="Hausse par événement">{"".join(out)}</svg>')


def svg_cmp_heures(series: list[dict], normal: dict, W: int = 1150, H: int = 270) -> str:
    """Jour moyen heure par heure, de 05h à 05h le lendemain : chaque événement et un jour normal (pointillé).
    Les pics propres à un événement le soir ou la nuit (concert, fête) sont signalés sur sa courbe."""
    n = len(HEURES_CMP)
    vmax = max([v for s in series for v in s["prof"].values()] + list(normal.values()) + [1])
    pas = graduation(vmax * 1.12)
    ymax = pas * 4
    g0, d0, t0, b0 = 50, 18, 16, 30
    X = lambda i: g0 + i * (W - g0 - d0) / (n - 1)
    Y = lambda v: t0 + (1 - v / ymax) * (H - t0 - b0)
    i_minuit = HEURES_CMP.index(0)
    out = [f'<rect x="{X(i_minuit) - .5 * (W - g0 - d0) / (n - 1):.1f}" y="{t0}" width="{W - d0 - X(i_minuit) + .5 * (W - g0 - d0) / (n - 1):.1f}" '
           f'height="{H - t0 - b0}" fill="#F4F6FB"/>',
           f'<text x="{(X(i_minuit) + X(n - 1)) / 2:.1f}" y="{t0 + 13}" text-anchor="middle" font-size="10" fill="#5B6E93">'
           f'après minuit (le lendemain)</text>']
    out += [f'<line x1="{g0}" x2="{W - d0}" y1="{Y(k * pas):.1f}" y2="{Y(k * pas):.1f}" stroke="{"#D5DDE8" if k == 0 else "#E9EFF7"}"/>'
            f'<text x="{g0 - 8}" y="{Y(k * pas) + 4:.1f}" text-anchor="end">{compact(k * pas) if k else "0"}</text>' for k in range(5)]
    out += [f'<text x="{X(i):.1f}" y="{H - 9}" text-anchor="middle">{h:02d}h</text>' for i, h in enumerate(HEURES_CMP) if i % 2 == 0]
    trace = lambda prof: "M" + " L".join(f"{X(i):.1f},{Y(prof.get(h, 0.0)):.1f}" for i, h in enumerate(HEURES_CMP))
    if any(normal.values()):
        out.append(f'<path d="{trace(normal)}" fill="none" stroke="#9AA8C2" stroke-width="1.6" stroke-dasharray="6 4"/>')
    for se in series:
        out.append(f'<path d="{trace(se["prof"])}" fill="none" stroke="{se["c"]}" stroke-width="2.2" stroke-linejoin="round"/>')
    # Pics du soir et de la nuit propres à un événement (au moins 10 % de son heure la plus chargée au-dessus d'un jour
    # normal) : un point sur sa courbe et son nom à droite ; 3 au plus (les plus fortes hausses), pour rester lisible.
    pics_soir = []
    for se in series:
        h = se.get("hausse_h")
        if h is None or h not in (20, 21, 22, 23, 0, 1, 2, 3, 4):
            continue
        hausse = se["prof"].get(h, 0.0) - se["prof_n"].get(h, 0.0)
        if hausse >= .1 * max(list(se["prof"].values()) or [1]):
            pics_soir.append((hausse, se, h))
    places = []
    for _, se, h in sorted(pics_soir, key=lambda x: -x[0])[:3]:
        i = HEURES_CMP.index(h)
        x, y = X(i), Y(se["prof"][h])
        out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4.5" fill="{se["c"]}" stroke="#fff" stroke-width="2"/>')
        texte = f'<tspan font-weight="700">{esc(se["court"])}</tspan> · pic à {h:02d}h'
        larg = len(se["court"]) * 7 + 70
        droite = x + 9 + larg <= W - 4
        places.append([y - 13, 14, x + 9 if droite else x - 9, droite, texte, larg])
    groupes: list[list] = []
    for pl in sorted(places, key=lambda pl: pl[2]):
        g = next((g for g in groupes if any(abs(q[2] - pl[2]) < max(q[5], pl[5]) for q in g)), None)
        (g.append(pl) if g else groupes.append([pl]))
    for g in groupes:
        _ecarter(g, 3, t0 + 18, H - b0)
        for y, _, x, droite, texte, _ in g:
            out.append(_texte_halo(x, y + 11, texte, "start" if droite else "end"))
    for i, h in enumerate(HEURES_CMP):
        lg = [(se["c"], se["court"], nb(se["prof"].get(h, 0.0))) for se in series]
        if any(normal.values()):
            lg.append(("#9AA8C2", "Jour normal", nb(normal.get(h, 0.0))))
        out.append(survol(X(i), (W - g0 - d0) / (n - 1) / 2, t0, H - b0, W, f"{h:02d}h – {(h + 1) % 24:02d}h", lg))
    return (f'<svg class="tb-svg" viewBox="0 0 {W} {H}" font-size="10.5" fill="#4A5F86" font-family="Plus Jakarta Sans, sans-serif" '
            f'role="img" aria-label="Jour moyen heure par heure">{"".join(out)}</svg>')


def html_cmp_cartes(lignes: list[dict], sens_lib: str) -> str:
    cartes = []
    for d in lignes:
        e, c = d["e"], d["c"]
        n_txt = f'{e.nb_jours} jour{"s" if e.nb_jours > 1 else ""}' + (" · en cours" if d["en_cours"] else "")
        moy = f' · {nb(d["moy"])} / jour' if d["moy"] is not None else ""
        rec = f'Jour record : {jour_court(d["record"][0])} · {nb(d["record"][1])}' if d["record"] and e.nb_jours > 1 else ""
        hh_ = d["hausse_h"]
        hausse = f'Plus forte hausse : {hh_:02d}h – {(hh_ + 1) % 24:02d}h' if hh_ is not None else ""
        cartes.append(
            f'<div class="tb-card tb-cmp-k" style="border-top-color:{c}"><div class="n">{esc(e.libelle)}</div>'
            f'<div class="d">{esc(dates_evt(e))} · {n_txt}</div>'
            f'<div class="v">{_signe(d["vs"])}<small> vs normale{" à date" if d["en_cours"] else ""}</small></div>'
            f'<div class="l">{nb(d["R"])} {sens_lib}{moy}</div>'
            + (f'<div class="l">{rec}</div>' if rec else "") + (f'<div class="l">{hausse}</div>' if hausse else "") + "</div>")
    return f'<div class="tb-cmp-ks">{"".join(cartes)}</div>'


def html_cmp_tableau(lignes: list[dict], sens_lib: str) -> str:
    corps = ""
    for d in lignes:
        e = d["e"]
        jours_txt = f'{e.nb_jours} ({d["n_f"]} à date)' if d["en_cours"] else str(e.nb_jours)
        moy = nb(d["moy"]) if d["moy"] is not None else "—"
        rec = f'{jour_court(d["record"][0])} · {nb(d["record"][1])}' if d["record"] else "—"
        gares = ", ".join(e.gares) or "Tout le réseau"
        corps += (f'<tr><td><span class="tb-cmp-p"><i style="background:{d["c"]}"></i>{esc(e.libelle)}</span></td>'
                  f'<td>{esc(dates_evt(e))}</td><td class="n">{jours_txt}</td><td>{esc(gares)}</td>'
                  f'<td class="n">{nb(d["R"])}</td><td class="n">{moy}</td><td class="n"><b>{_signe(d["vs"])}</b></td>'
                  f'<td>{rec}</td><td><span class="tb-lien" data-clic="voir:{esc(e.code)}">Voir la page ›</span></td></tr>')
    return (f'<div class="tb-card tb-pad"><div class="tb-jt">{ICO["calendrier"]}Récapitulatif <span>(« Voir la page » ouvre la page '
            f'de l’événement, même sans onglet dans le menu)</span></div><table class="tb-cmp-t"><tr><th>Événement</th><th>Dates</th>'
            f'<th class="n">Jours</th><th>Gares de l’événement</th><th class="n">Voyageurs ({sens_lib})</th><th class="n">Moyenne / jour</th>'
            f'<th class="n">Vs normale</th><th>Jour record</th><th></th></tr>{corps}</table></div>')


def cmp_retenir(lignes: list[dict]) -> str:
    """Phrase « À retenir », tirée des chiffres."""
    avec = [d for d in lignes if d["vs"] is not None]
    morceaux = []
    if avec:
        haut = max(avec, key=lambda d: d["vs"])
        morceaux.append(f"plus forte hausse : {haut['e'].libelle} ({_signe(haut['vs'])})")
        if len(avec) > 1:
            bas = min(avec, key=lambda d: d["vs"])
            morceaux.append(f"la plus faible : {bas['e'].libelle} ({_signe(bas['vs'])})")
    soirs = [d for d in lignes if d["hausse_h"] in (20, 21, 22, 23, 0, 1, 2, 3, 4)]
    if soirs:
        morceaux.append(", ".join(f"{d['e'].court} ({d['hausse_h']:02d}h)" for d in soirs) + " : hausse surtout le soir")
    for d in lignes:
        if d["en_cours"]:
            morceaux.append(f"{d['e'].libelle} est en cours : comparé à date ({d['n_f']} jour{'s' if d['n_f'] > 1 else ''} "
                            f"terminé{'s' if d['n_f'] > 1 else ''} sur {d['e'].nb_jours})")
    if not morceaux:
        return ""
    t = " · ".join(morceaux)
    return t[0].upper() + t[1:] + "."


# ═══════════════════════════════ Pages ═══════════════════════════════
# Pages du menu : parametres.toml, ou la page d'admin (Réglages du tableau de bord), qui l'emporte.
PAGE_DEFAUT = "suivi" if not REEL and PARAM.page_suivi else "frequentation"
NAV_TV = [("tv", "Écran<br>TV", "tv", "tv")]  # plein écran pour les écrans muraux (adresse directe : ?page=tv)


def libelle_nav(e: Evenement) -> str:
    """Nom de l'événement sur deux lignes courtes pour le menu : « JOJ<br>Dakar 2026 », « Festival<br>Diamniadio »."""
    court = e.court if len(e.court) <= 14 else e.libelle.split()[0]
    ligne2 = ""
    for m in [m for m in e.libelle.split() if m not in court.split()]:
        if len(ligne2) + len(m) + 1 > 14:
            break
        ligne2 = f"{ligne2} {m}".strip()
    return esc(court) + (f"<br>{esc(ligne2)}" if ligne2 else "")


# Onglet de l'événement : visible de N jours avant son début à N jours après sa fin ([evenements] de parametres.toml)
EVT_ACTIF = None if ERREUR_PARAMETRES else evenement_actif()
NAV_EVT = [("evenement", libelle_nav(EVT_ACTIF), EVT_ACTIF.icone, "evenement")] if EVT_ACTIF else []
# Onglets d'événements terminés gardés au menu (page d'admin, 3 au plus), du plus récent au plus ancien : leur page est un bilan
_J_MENU = maintenant().date()
EVT_REAFFICHES = [] if ERREUR_PARAMETRES or not PARAM.evt_reaffiches else sorted(
    (e for e in evenements_historique() if e.code in PARAM.evt_reaffiches and e.fin < _J_MENU
     and not (EVT_ACTIF and e.code == EVT_ACTIF.code)), key=lambda e: e.fin, reverse=True)[:REAFFICHES_MAX]
NAV_PASSES = [(f"evt_{e.code}", libelle_nav(e), e.icone, f"evt_{e.code}", dates_nav(e)) for e in EVT_REAFFICHES]
NAV = [("frequentation", "Fréquentation", "groupe", "frequentation"), *NAV_EVT, *NAV_PASSES,
       *([("suivi", "Suivi des<br>trains", "train", "suivi")] if PARAM.page_suivi else []),
       *([("charge", "Serpent<br>de charge", "reseau", "charge")] if PARAM.page_charge else []),
       *([("comparaison", "Comparaison", "barres", "comparaison")] if PARAM.page_comparaison else []),
       *(NAV_TV if PARAM.page_tv_menu else [])]
PAGES = tuple(cle for cle, *_ in NAV)
PAGES_ADRESSE = PAGES if "tv" in PAGES else (*PAGES, "tv")  # les écrans TV gardent leur adresse, même hors du menu


def page_connue(page) -> bool:
    """Page du menu, écran TV, ou page de n'importe quel événement des deux dernières années (« evt_<code> », ouverte
    depuis la page Comparaison même s'il n'a pas d'onglet)."""
    if not isinstance(page, str):
        return False
    if page in PAGES_ADRESSE:
        return True
    return page.startswith("evt_") and CODE_EVENEMENT.fullmatch(page[4:]) is not None and evt_par_code(page[4:]) is not None

ss = st.session_state
_demande = {"joj": "evenement"}.get(st.query_params.get("page"), st.query_params.get("page"))  # anciens liens « ?page=joj »
if page_connue(_demande) and _demande != ss.get("page") and not ss.get("_nav_interne"):
    ss.page = _demande  # adresse directe, par exemple « ?page=tv » ou « ?page=evenement »
if not page_connue(ss.get("page")):
    ss.page = PAGE_DEFAUT
ss["_nav_interne"] = False
ss.setdefault("train_sel", "T2")
ss.setdefault("tous", False)


def aller(page: str):
    ss.page = page
    ss["_nav_interne"] = True
    try:
        st.query_params["page"] = page
    except Exception:
        pass


def choisir(tid: str):
    ss.train_sel = tid


def basculer_tous():
    ss.tous = not ss.tous


def segment(label: str, options: list[str], key: str, conteneur=st) -> str:
    if hasattr(conteneur, "segmented_control"):
        v = conteneur.segmented_control(label, options, key=key, default=options[0], label_visibility="collapsed")
    else:
        v = conteneur.radio(label, options, key=key, horizontal=True, label_visibility="collapsed")
    return v or options[0]


def barre_laterale():
    with st.container(key="sidebar"):
        md(f'<div class="tb-logo tb-logo-haut">{html_logo("rouge", largeur=168)}</div>')
        for cle, lib, ic, cible, *sous in NAV:
            with st.container(key=f"nav_{cle}"):
                dates = f"<em>{esc(sous[0])}</em>" if sous else ""  # dates d'un événement terminé, sous son nom
                md(f'<div class="tb-navi{" actif" if cle == ss.page else ""}">{ICO[ic]}<span>{lib.replace("<br>", " ")}{dates}</span></div>')
                st.button(lib.replace("<br>", " "), key=f"navbtn_{cle}", on_click=aller, args=(cible,))
        source_txt = ('<i></i><span>Données en<br>temps réel</span>' if REEL else
                      '<i style="background:#8FB8FF;box-shadow:0 0 0 3px rgba(143,184,255,.25)"></i>'
                      '<span>Données de<br>démonstration</span>')
        embleme = f'<img src="{EVT_ACTIF.embleme}" width="104" alt="">' if EVT_ACTIF and EVT_ACTIF.embleme else ""
        md(f'<div class="tb-bas"><div class="tb-gtfs">{source_txt}</div>'
           f'<div class="tb-logo">{embleme}</div></div>')


@st.fragment(run_every=RAFRAICHISSEMENT)
def page_suivi():
    _reglages_a_jour()
    try:
        d = charger_donnees()
    except ErreurDonnees as e:
        md(html_entete(maintenant(), "Suivi des trains", "Horaires GTFS et positions simulées", ("GTFS indisponible", ROUGE)))
        md(html_erreur(e.titre, e.detail, e.conseil)); return
    trains = d["trains"]
    ids = {t["id"] for t in trains}
    # Clics reçus : train (à suivre), gare (trains attendus à cette gare)
    for v in clics("suivi"):
        if v.startswith("train:") and v[6:] in ids:
            ss.train_sel = v[6:]
        elif v.startswith("gare:") and v[5:] in NOMS:
            ss["gare_suivi"] = None if ss.get("gare_suivi") == v[5:] else v[5:]
        elif v in ("retirer:gare", "effacer"):
            ss["gare_suivi"] = None
    g_sel = ss.get("gare_suivi") if ss.get("gare_suivi") in NOMS else None
    md(html_entete(d["maj"], "Suivi des trains", "Horaires GTFS · positions calculées à l'instant présent"))
    md(html_bandeau_gtfs(d))
    if not trains:
        dep, tid = prochain_depart(d)
        md(html_kpis(d))
        bloc("", "clic_suivi_carte", doc=html_carte([], None, a_venir=d.get("a_venir"), clic=True, gare_sel=g_sel), hauteur=326)
        md(f'<div class="tb-card tb-pad"><b>Aucun train en ligne à {d["maj"]:%Hh%M} selon les horaires GTFS.</b> '
           f'<span class="sm">Prochain départ de {esc(NOMS[0])} : {dep:%Hh%M} (train {esc(tid)}).</span></div>')
        return
    if ss.train_sel not in ids:
        ss.train_sel = trains[0]["id"]
    t_sel = next(t for t in trains if t["id"] == ss.train_sel)
    passages = {}
    if g_sel:
        gi = NOMS.index(g_sel)
        passages = {t["id"]: m for t in trains if (m := passage_gare(t, gi)) is not None}

    gauche, droite = st.columns([2.74, 1])

    with gauche:
        bloc(html_filtres([(f"Gare : {g_sel}", "retirer:gare")] if g_sel else [],
                          "Cliquez sur un train (carte, tableau) pour le suivre, ou sur une gare (carte, ligne) pour voir "
                          "les trains qui y sont attendus. Cliquez à nouveau sur la gare pour annuler."), "clic_suivi_filtres")
        if g_sel:
            montees = None
            try:
                if REEL:
                    montees = _somme(freq_base()["F"].get("m60", {}), [g_sel], "E")
                else:
                    montees = flux_h(g_sel, d["maj"].date(), d["maj"].hour, "e")
            except ErreurDonnees as e:
                JOURNAL.warning("Suivi : montées non affichées (%s)", e.titre)
            md(html_kpis_gare(d, g_sel, montees))
        else:
            md(html_kpis(d))
        bloc("", "clic_suivi_carte", doc=html_carte(trains, ss.train_sel, a_venir=d.get("a_venir"), clic=True, gare_sel=g_sel),
             hauteur=326)
        bloc(html_ligne(t_sel, g_sel), "clic_suivi_ligne")
        with st.container(key="tableau"):
            if g_sel:
                liste_t = sorted((t for t in trains if t["id"] in passages), key=lambda t: passages[t["id"]])
            else:
                liste_t = trains if ss.tous else trains[:5]
            bloc(html_tableau(liste_t, ss.train_sel, g_sel, passages), "clic_suivi_tableau")
            if not g_sel:
                st.button("Réduire la liste  ↑" if ss.tous else "Voir tous les trains  →", key="voir_tous", on_click=basculer_tous)

    with droite, st.container(key="panneau"):
        c1, c2 = st.columns([1.2, 1], vertical_alignment="center")
        md('<div class="tb-ptitle">Liste des trains</div>' if not g_sel else
           f'<div class="tb-ptitle">Liste des trains<small>attendus à {esc(g_sel)}</small></div>', c1)
        choix_ligne = c2.selectbox("Ligne", LIGNES, key="filtre_ligne", label_visibility="collapsed")
        recherche = st.text_input("Recherche", key="recherche", placeholder="Rechercher un train, une gare…",
                                  label_visibility="collapsed")
        liste = filtrer(trains, choix_ligne, recherche)
        if g_sel:
            liste = sorted((t for t in liste if t["id"] in passages), key=lambda t: passages[t["id"]])
        if not liste:
            md('<div class="tb-vide">Aucun train ne correspond à votre recherche.</div>' if not g_sel else
               f'<div class="tb-vide">Aucun train en ligne n’est attendu à {esc(g_sel)}.</div>')
        for t in liste:
            with st.container(key=f"carte_{t['id']}"):
                md(html_carte_train(t, t["id"] == ss.train_sel))
                st.button(f"Suivre le train {t['id']}", key=f"choix_{t['id']}", on_click=choisir, args=(t["id"],))


def sur(fonction, *args) -> str:
    """Rend un bloc ; si ses données sont illisibles, affiche l'erreur à sa place sans bloquer les autres blocs."""
    try:
        return fonction(*args)
    except ErreurDonnees as e:
        return html_erreur(e.titre, e.detail, e.conseil)


@st.fragment(run_every=RAFRAICHISSEMENT)
def page_frequentation():
    _reglages_a_jour()
    titre, sous = "Fréquentation des gares", "Entrées et sorties · dernier lot disponible (30 min)"
    try:
        b = freq_base()
    except ErreurDonnees as e:  # connexion ou requête des validations en échec : rien d'autre à montrer
        md(html_entete(maintenant(), titre, sous, etat_donnees(None, erreur=True)))
        md(html_erreur(e.titre, e.detail, e.conseil))
        return
    opts, J = b["options"], b["J"]
    # Clics reçus depuis l'affichage précédent : gare (filtre commun avec l'onglet de l'événement), heure, lien
    for v in clics("freq"):
        if v.startswith("gare:"):
            basculer_gare(v[5:], opts)
        elif v.startswith("heure:"):
            h = int(v[6:])
            ss["heure_freq"] = None if ss.get("heure_freq") == (J.isoformat(), h) else (J.isoformat(), h)
        elif v == "retirer:gare":
            ss["perimetre"] = TOUTES
        elif v == "retirer:heure":
            ss["heure_freq"] = None
        elif v == "effacer":
            ss["perimetre"], ss["heure_freq"] = TOUTES, None
        elif v == "nav:evenement":
            aller("evenement")
            st.rerun()
    perimetre = perimetre_courant(opts)
    choix_h = ss.get("heure_freq")
    heure = choix_h[1] if isinstance(choix_h, (tuple, list)) and len(choix_h) == 2 and choix_h[0] == J.isoformat() else None
    md(html_entete(b["now"], titre, sous, etat_donnees(b)))
    with st.container(key="bloc_ctrl"):
        a, c = st.columns([1.3, 2.1], vertical_alignment="center")
        ss["zone"] = perimetre
        a.selectbox("Périmètre", list(opts), key="zone", label_visibility="collapsed", on_change=_choix_perimetre, args=("zone",))
        G = opts[perimetre]
        noms = ", ".join(G) if len(G) <= 6 else f"{len(G)} gares"
        if not REEL:
            maj = f"mis à jour à {b['now']:%H:%M}"
        elif b["du_jour"]:
            maj = f"dernière validation reçue à {hh(b['der'])}"
        else:
            maj = "aucune validation reçue aujourd'hui"
        md(f'<div class="tb-ctrl-t">Gares : {esc(noms)} · cumul depuis l\'ouverture ({b["ouv"]:02d}h00) · {maj}</div>', c)
    for message in b["avert"]:
        md(f'<div class="tb-sim"><b>!</b><span>{esc(message)}</span></div>')
    md(html_alerte_evenements())
    try:
        fh = freq_heure(b, heure) if heure is not None else None
    except ErreurDonnees as e:
        md(html_erreur(e.titre, e.detail, e.conseil))
        fh = None
    puces = puce_perimetre(perimetre) + ([(f"Heure : {lib_heure(fh)}", "retirer:heure")] if fh else [])
    bloc(html_filtres(puces, "Cliquez sur une gare (classements, flux) ou sur une heure (graphique des prévisions, carte de chaleur) : "
                             "toute la page se filtre. Cliquez à nouveau pour annuler."), "clic_freq_filtres")
    md(html_freq_cartes(b, G, perimetre, fh))
    e = evenement_actif(J)
    hero = sur(html_hero, b, G, perimetre, fh)
    bloc(f'<div class="tb-g tb-g2j">{hero}{sur(html_evt_resume, b, G, perimetre, e)}</div>' if e else hero, "clic_freq_haut")
    bloc(html_top5(b, G, perimetre, fh), "clic_freq_top5")
    bloc(sur(html_prevision, b, G, perimetre, heure), "clic_freq_prevision")
    g, dr = st.columns([1.25, 1])
    with g, st.container(key="bloc_affluence"):
        md(f'<div class="tb-ct">Affluence habituelle <span>(moyenne des {b["N"]} dernières semaines)</span></div>')
        mode = segment("Mesure", ["Entrées", "Sorties", "Total"], "aff_mode")
        md(f'<div class="tb-ctrl-t" style="text-align:left">{texte_horaires(J)} · cliquez sur une case pour filtrer la page sur cette heure</div>')
        bloc(sur(html_heatmap, b, G, mode, heure), "clic_freq_chaleur")
    bloc(html_flux(b, G, perimetre, fh), "clic_freq_flux", dr)


@st.fragment(run_every=RAFRAICHISSEMENT)
def page_charge():
    _reglages_a_jour()
    try:
        d = charger_donnees()
    except ErreurDonnees as e:
        md(html_entete(maintenant(), "Serpent de charge", "GTFS théorique + fréquentation", ("GTFS indisponible", ROUGE)))
        md(html_erreur(e.titre, e.detail, e.conseil)); return
    trains, maj = d["trains"], d["maj"]
    # Clics reçus : une seule sélection à la fois (tronçon, gare ou train) ; un second clic l'annule
    for v in clics("charge"):
        nouveau = None
        if v.startswith("troncon:"):
            _, i, sn = v.split(":")
            nouveau = {"t": "troncon", "i": int(i), "sens": int(sn)}
        elif v.startswith("gare:"):
            nouveau = {"t": "gare", "g": v[5:]}
        elif v.startswith("train:"):
            nouveau = {"t": "train", "id": v[6:]}
        ss["sel_charge"] = None if ss.get("sel_charge") == nouveau else nouveau
    sel = ss.get("sel_charge")
    if sel and not ((sel["t"] == "troncon" and 0 <= sel["i"] < len(NOMS) - 1) or (sel["t"] == "gare" and sel["g"] in NOMS)
                    or (sel["t"] == "train" and sel["id"] in {t["id"] for t in trains})):
        sel = ss["sel_charge"] = None  # train arrivé au terminus, gare ou tronçon inconnus
    try:
        b_flux = freq_base() if REEL else None
    except ErreurDonnees as e:
        b_flux = None
        md(html_erreur(e.titre, e.detail, e.conseil))
    ch = charge_reseau(maj, b_flux, d)
    md(html_entete(maj, "Serpent de charge", "Flux voyageurs (dernier lot) et charge estimée"))
    ref_txt = f"validations jusqu’à {hh(b_flux['t_ref'])}" if b_flux and b_flux.get("der") else "aucune validation récente disponible"
    md(f'<div class="tb-sim"><b>i</b><span>Horaires GTFS théoriques · charge estimée sur la dernière fenêtre de 60 min ({esc(ref_txt)}) · collecte des validations toutes les 30 min · positions simulées.</span></div>')
    with st.container(key="bloc_ctrl"):
        a, _, e = st.columns([2.8, .9, 1], vertical_alignment="center")
        if sel:
            puce = {"troncon": lambda: f"Tronçon : {nom_troncon(sel['i'], sel['sens'])}", "gare": lambda: f"Gare : {sel['g']}",
                    "train": lambda: f"Train : {sel['id']}"}[sel["t"]]()
            bloc(html_filtres([(puce, "retirer:sel")], ""), "clic_charge_filtres", a)
        else:
            bloc(html_filtres([], "Cliquez sur un tronçon du serpent, une gare ou un train (carte, tableau) : toute la page se filtre. "
                                  "Cliquez à nouveau pour annuler."), "clic_charge_filtres", a)
        choix = e.selectbox("Ligne", LIGNES, key="charge_ligne", label_visibility="collapsed")
    sens_vis = (1, -1) if choix == LIGNES[0] else ((1,) if choix == LIGNES[1] else (-1,))
    if sel and sel["t"] == "troncon" and sel["sens"] not in sens_vis:
        sens_vis = (1, -1)  # le tronçon choisi reste visible, quel que soit le filtre « Ligne »
    charges = {t["id"]: charge_train(t, ch) for t in trains}
    liste = [t for t in trains if t["sens"] in sens_vis]
    passages = None
    if sel and sel["t"] == "troncon":  # trains sur le tronçon ou qui vont le traverser, du plus proche au plus loin
        i, sn = sel["i"], sel["sens"]
        liste = sorted((t for t in trains if t["sens"] == sn and (pk_vers_idx(t["pk"]) < i + 1 if sn > 0 else pk_vers_idx(t["pk"]) > i)),
                       key=lambda t: abs(pk_vers_idx(t["pk"]) - (i if sn > 0 else i + 1)))
    elif sel and sel["t"] == "gare":
        gi = NOMS.index(sel["g"])
        passages = {t["id"]: m for t in trains if (m := passage_gare(t, gi)) is not None}
        liste = sorted((t for t in trains if t["id"] in passages), key=lambda t: passages[t["id"]])
    md(html_charge_kpis(liste, charges, ch, sens_vis, sel, trains))
    gris = ["#C9D6E8"] * (len(NOMS) - 1)
    couleurs = {"a": [niveau(p) for p in ch["pct_a"]] if 1 in sens_vis else gris,
                "r": [niveau(p) for p in ch["pct_r"]] if -1 in sens_vis else gris}
    if sel and sel["t"] == "troncon":  # seul le tronçon choisi reste en couleur
        cle_s = "a" if sel["sens"] > 0 else "r"
        couleurs = {"a": list(gris), "r": list(gris)}
        couleurs[cle_s][sel["i"]] = niveau((ch["pct_a"] if sel["sens"] > 0 else ch["pct_r"])[sel["i"]])
    t_carte = sel["id"] if sel and sel["t"] == "train" else None
    bloc("", "clic_charge_carte", doc=html_carte([t for t in trains if t["sens"] in sens_vis or t["id"] == t_carte], t_carte, couleurs,
                                                 LEG_CHARGE, "Réseau et charge des trains", 4.5,
                                                 a_venir=d.get("a_venir") if not sel else None, clic=True,
                                                 gare_sel=sel["g"] if sel and sel["t"] == "gare" else None), hauteur=336)
    bloc(html_serpent(ch, sens_vis, sel, trains), "clic_charge_serpent")
    g, dr = st.columns([1.6, 1])
    bloc(html_detail_charge(liste if sel and sel["t"] != "train" else [t for t in trains if t["sens"] in sens_vis or t["id"] == t_carte],
                            charges, sel, passages), "clic_charge_trains", g)
    bloc(html_montees(ch, sel), "clic_charge_montees", dr)
    with st.container(key="bloc_info"):
        i1, i2 = st.columns([4.2, 1], vertical_alignment="center")
        md(f'<div class="tb-info"><b>{ICO["info"]}</b><span>Le serpent de charge estime l\'occupation de chaque tronçon à partir des '
           f'entrées et sorties de l\'heure en cours, de l\'offre en trains et de la capacité des rames.</span></div>', i1)
        if i2.button("Voir la carte détaillée  →", key="voir_carte"):
            aller("suivi")
            st.rerun()


@st.fragment(run_every=RAFRAICHISSEMENT)
def page_comparaison():
    """Événements côte à côte : choisis par le visiteur (les plus récents à l'ouverture), sur un périmètre et un sens."""
    _reglages_a_jour()
    titre, sous = "Comparaison des événements", "Fréquentation pendant chaque événement, comparée à une période normale"
    try:
        b = freq_base()
    except ErreurDonnees as e:
        md(html_entete(maintenant(), titre, sous, etat_donnees(None, erreur=True)))
        md(html_erreur(e.titre, e.detail, e.conseil))
        return
    opts, J = b["options"], b["J"]
    for v in clics("cmp"):  # « Voir la page » du récapitulatif
        if v.startswith("voir:"):
            aller("evenement" if EVT_ACTIF and v[5:] == EVT_ACTIF.code else f"evt_{v[5:]}")
            st.rerun()
    md(html_entete(b["now"], titre, sous, etat_donnees(b)))
    tous = evenements_comparables(J)
    if not tous:
        e = _ECHEC_HIST.get("erreur")
        if e:
            md(html_erreur(e.titre, e.detail, e.conseil))
        else:
            md('<div class="tb-card tb-pad"><b>Aucun événement à comparer.</b> <span class="sm">La page compare les '
               'événements de la table ref_evenements commencés depuis deux ans au plus.</span></div>')
        return
    par_code = {e.code: e for e in tous}
    ss["cmp_evts"] = [c for c in ss.get("cmp_evts", [e.code for e in tous[:CMP_DEFAUT]]) if c in par_code][:CMP_MAX]
    perimetre = perimetre_courant(opts)
    with st.container(key="bloc_ctrl"):
        a_, g_, s_, v_ = st.columns([3.3, 1.35, 1, 1.55], vertical_alignment="center")
        a_.multiselect("Événements comparés", list(par_code), key="cmp_evts", max_selections=CMP_MAX,
                       format_func=lambda c: f"{par_code[c].libelle} · {dates_evt(par_code[c])}",
                       placeholder=f"Choisir des événements ({CMP_MAX} au plus)", label_visibility="collapsed")
        ss["zone_cmp"] = perimetre
        g_.selectbox("Périmètre", list(opts), key="zone_cmp", label_visibility="collapsed",
                     on_change=_choix_perimetre, args=("zone_cmp",))
        sens = "E" if segment("Mesure", ["Entrées", "Sorties"], "cmp_sens", s_) == "Entrées" else "S"
        vue = "ecart" if segment("Afficher", ["Écart à la normale", "Voyageurs"], "cmp_vue", v_).startswith("Écart") else "voyageurs"
    choix = ss.get("cmp_evts") or []
    if not choix:
        md('<div class="tb-card tb-pad"><b>Choisissez au moins un événement</b> <span class="sm">dans la liste ci-dessus '
           f'({CMP_MAX} au plus).</span></div>')
        return
    G = opts[perimetre]
    couleurs = couleurs_cmp(choix)
    lignes, erreurs = [], []
    for c in choix:
        try:
            d = cmp_evenement(b, G, par_code[c], sens)
        except ErreurDonnees as err:
            erreurs.append(err)
            continue
        d["c"] = couleurs[c]
        lignes.append(d)
    if erreurs:
        md(html_erreur(erreurs[0].titre, erreurs[0].detail, erreurs[0].conseil))
    if not lignes:
        return
    mot = "entrées" if sens == "E" else "sorties"
    portee = esc(cible_txt(perimetre, G))
    md(html_cmp_cartes(lignes, mot))
    g, dr = st.columns([2.05, 1])
    series_j = [dict(nom=d["e"].libelle, court=d["e"].court, c=d["c"], en_cours=d["en_cours"],
                     vals=d["ecarts"] if vue == "ecart" else d["reel"]) for d in lignes]
    titre_j = "Écart à la normale, jour après jour" if vue == "ecart" else f"{mot.capitalize()} par jour"
    md(f'<div class="tb-card tb-pad"><div class="tb-jt">{ICO["courbe"]}{titre_j} <span>({mot} · {portee} · '
       f'J1 = premier jour de chaque événement)</span></div>{svg_cmp_jours(series_j, vue)}'
       '<div class="tb-jn">Un point seul : un événement d’un jour. Rond vide : dernier jour terminé d’un événement en cours.</div></div>', g)
    series_b = [dict(nom=d["e"].libelle, c=d["c"],
                     v=d["vs"] if vue == "ecart" else (round(d["moy"]) if d["moy"] is not None else None),
                     note=f'à date ({d["n_f"]} j. sur {d["e"].nb_jours})' if d["en_cours"] else "") for d in lignes]
    titre_b = "Hausse sur tout l’événement" if vue == "ecart" else f"{mot.capitalize()} par jour, en moyenne"
    note_b = ("Écart de tous les jours de l’événement à leur normale ; à date pour un événement en cours." if vue == "ecart"
              else "Moyenne des journées terminées : elle compare des événements de durées différentes.")
    md(f'<div class="tb-card tb-pad"><div class="tb-jt">{ICO["barres"]}{titre_b}</div><div class="tb-cmp-b">'
       f'{svg_cmp_barres(series_b, vue)}</div><div class="tb-jn">{note_b}</div></div>', dr)
    normal = {h: sum(d["prof_n"][h] for d in lignes) / len(lignes) for h in HEURES_CMP}
    legende = ("".join(f'<span><i style="background:{d["c"]}"></i>{esc(d["e"].libelle)}</span>' for d in lignes)
               + '<span><i class="tiret"></i>Jour normal</span>')
    md(f'<div class="tb-card tb-pad"><div class="tb-jt">{ICO["horloge"]}Jour moyen, heure par heure <span>({mot} par heure · '
       f'de 05h à 05h le lendemain · journées terminées)</span></div><div class="tb-jl tb-cmp-l">{legende}</div>'
       f'{svg_cmp_heures([dict(court=d["e"].court, c=d["c"], prof=d["prof"], prof_n=d["prof_n"], hausse_h=d["hausse_h"]) for d in lignes], normal)}</div>')
    bloc(html_cmp_tableau(lignes, mot), "clic_cmp_tableau")
    phrase = cmp_retenir(lignes)
    if phrase:
        md(f'<div class="tb-jr-m bleu seul">{ICO["ampoule"]}<b>À retenir</b><i></i><span>{esc(phrase)}</span></div>')
    md(f'<div class="tb-jn">Normale : même jour de la semaine, médiane des {b["N"]} semaines avant chaque événement '
       '(« Semaines de référence » de la page d’admin). Un événement en cours est comparé à date ; ses courbes s’arrêtent au '
       'dernier jour terminé. Jour moyen : de 05h à 05h le lendemain, pour garder la nuit d’un événement avec sa soirée. '
       'Jour normal : moyenne des périodes de référence des événements choisis.</div>')


@st.fragment(run_every=RAFRAICHISSEMENT)
def page_tv():
    """Écran mural synthétique, un seul affichage 1920 × 1080 sans défilement, toutes les gares, sans commandes :
    4 grands chiffres · gares les plus affluentes (dernier lot) · top 5 du jour (cumul) · réel vs prévision · à retenir.
    Adresse directe : ?page=tv"""
    _reglages_a_jour()
    try:
        b = freq_base()
    except ErreurDonnees as e:
        md('<div class="tvx-w"><div class="tvx">' + html_tv_entete(maintenant(), etat_donnees(None, erreur=True))
           + '<div class="tvx-err">' + html_erreur(e.titre, e.detail, e.conseil) + "</div></div></div>")
        return
    G = b["options"][TOUTES]
    a, evt = None, evenement_actif(b["J"])
    if evt:
        try:
            a = evt_analyse(b, G, evt)
        except ErreurDonnees as e:
            JOURNAL.warning("Écran TV : analyses de l'événement non affichées (%s)", e.titre)
    md('<div class="tvx-w"><div class="tvx">' + html_tv_entete(b["now"], etat_donnees(b)) + '<div class="tvx-p">'
       + html_tv_kpis(b, G, a)
       + f'<div class="tvx-m">{sur(html_tv_gares, b, G)}{html_tv_cumul(b, G)}{sur(html_tv_evolution, b, G, a)}</div>'
       + html_tv_retenir(b, G, a) + "</div></div></div>")


st.markdown(f"<style>/* tb-styles */\n{CSS}</style>", unsafe_allow_html=True)
if ERREUR_PARAMETRES:  # réglage invalide : on le dit clairement, sans afficher de chiffres
    barre_laterale()
    md(html_entete(maintenant(), "Fréquentation des gares", "Entrées et sorties · dernier lot disponible (30 min)", ("Réglages à corriger", ROUGE)))
    md(html_erreur("Réglage invalide", ERREUR_PARAMETRES, "Corriger le fichier indiqué puis recharger la page (touche F5).",
                   entete="Réglages à corriger"))
elif ss.page == "tv":
    st.markdown(f"<style>{CSS_TV}</style>", unsafe_allow_html=True)
    components.html(AJUSTE_TV, height=0)
    st.button("Quitter l'affichage TV", key="quitter_tv", on_click=aller, args=("frequentation",))
    page_tv()
else:
    barre_laterale()
    if ss.page.startswith("evt_"):
        page_evenement(ss.page[4:])
    else:
        {"suivi": page_suivi, "frequentation": page_frequentation, "charge": page_charge, "evenement": page_evenement,
         "comparaison": page_comparaison}[ss.page]()