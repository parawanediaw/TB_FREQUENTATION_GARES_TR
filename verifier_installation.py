"""
Vérification de l'installation du tableau de bord « Fréquentation des gares ».

Contrôle, dans l'ordre : les réglages, le pilote ODBC, la connexion à SQL Server,
puis chacune des trois requêtes du dossier sql/ (colonnes, valeurs, durée).

    python verifier_installation.py              vérification complète
    python verifier_installation.py --colonnes   liste les colonnes des tables (aide pour écrire les requêtes)
    python verifier_installation.py --admin      vérifie le service de la page d'admin des événements, avec SES
                                                 identifiants : à lancer depuis le dossier du service, avec son compte
        cd /var/lib/frequentation-gares && sudo -u frequentation-admin <projet>/.venv/bin/python <projet>/verifier_installation.py --admin
"""
from __future__ import annotations

import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

# Accents et symboles lisibles même si la sortie est redirigée vers un fichier
for flux in (sys.stdout, sys.stderr):
    try:
        flux.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

LARGEUR = 72
OK, KO, AV = "✓", "✗", "⚠"
SEUIL_LENT = 3.0  # secondes
TABLES = ("Validations_load_30mn", "Ref_Gares", "validations_horaires_forecast", "ref_evenements")


def bandeau(titre: str):
    from parametres import VERSION_PROJET
    print("=" * LARGEUR)
    print(f"  {titre}   (version {VERSION_PROJET})")
    print("=" * LARGEUR)


class Bilan:
    def __init__(self):
        self.erreurs, self.alertes = 0, 0

    def ok(self, msg):
        print(f"   {OK} {msg}")

    def ko(self, msg, conseil=""):
        self.erreurs += 1
        print(f"   {KO} {msg}")
        if conseil:
            print(f"     → {conseil}")

    def av(self, msg, conseil=""):
        self.alertes += 1
        print(f"   {AV} {msg}")
        if conseil:
            print(f"     → {conseil}")

    def precision(self, msg, conseil="", sql=""):
        """Détail d'une alerte déjà comptée : cause trouvée, ce qu'il faut faire, instruction prête à copier."""
        print(f"     · {msg}")
        if conseil:
            print(f"       → {conseil}")
        for ligne in sql.splitlines():
            print(f"         {ligne}")


def nb(n: float) -> str:
    return f"{n:,.0f}".replace(",", " ")


# ═══════════════════ Requête lente : pourquoi l'index ne sert pas ═══════════════════
# Un index sur la date ne sert que si trois conditions sont réunies :
#   1. la requête renvoie la colonne indexée telle quelle en date_heure (sans fonction autour) ;
#   2. cette colonne est une vraie date-heure, pas du texte ;
#   3. l'index contient toutes les colonnes que la requête lit dans la table (index « couvrant »).
# Sinon SQL Server lit toute la table, historique compris. Le diagnostic lit la requête
# sql/1_validations.sql et la description des index de la table (deux SELECT sur le catalogue).
TYPES_TEXTE = {"char", "varchar", "nchar", "nvarchar", "text", "ntext"}
TYPES_DATE = {"date", "datetime", "datetime2", "smalldatetime", "datetimeoffset"}
MOTS_SQL = {"where", "join", "left", "right", "inner", "full", "cross", "outer", "group", "on", "with", "order", "union"}


def _hors_parentheses(texte: str) -> list[str]:
    """Découpe une liste SELECT aux virgules qui ne sont pas entre parenthèses."""
    morceaux, profondeur, debut = [], 0, 0
    for i, car in enumerate(texte):
        if car == "(":
            profondeur += 1
        elif car == ")":
            profondeur -= 1
        elif car == "," and profondeur == 0:
            morceaux.append(texte[debut:i])
            debut = i + 1
    morceaux.append(texte[debut:])
    return morceaux


def analyser_requete_validations(sql: str) -> dict | None:
    """Table lue par sql/1_validations.sql, son alias, l'expression renvoyée en date_heure et les colonnes lues.
    None si la requête n'a pas la forme attendue (SELECT … AS date_heure … FROM table AS alias …)."""
    from parametres import sans_commentaires
    code = sans_commentaires(sql)
    m_select = re.search(r"(?i)\bSELECT\b", code)
    m_date = re.search(r"(?i)\bAS\s+\[?date_heure\]?(?!\w)", code)
    m_from = re.search(r"(?i)\bFROM\s+((?:\[?\w+\]?\.){0,2}\[?\w+\]?)(?:\s+(?:AS\s+)?\[?(\w+)\]?)?", code)
    if not (m_select and m_date and m_from) or not m_select.end() <= m_date.start() < m_from.start():
        return None
    liste = re.sub(r"(?is)^\s*(?:DISTINCT\s+)?(?:TOP\s*\(?\s*\d+\s*\)?\s*(?:PERCENT\s+)?)?", "",
                   code[m_select.end():m_date.start()])
    expression = " ".join(_hors_parentheses(liste)[-1].split())
    table = m_from.group(1).replace("[", "").replace("]", "")
    alias = m_from.group(2) if m_from.group(2) and m_from.group(2).lower() not in MOTS_SQL else table.split(".")[-1]
    m_col = re.fullmatch(r"(?:\[?(\w+)\]?\.)?\[?(\w+)\]?", expression)
    colonne_date = (m_col.group(2) if m_col and (m_col.group(1) is None or m_col.group(1).lower() == alias.lower())
                    else None)
    lues = {c.lower(): c for c in re.findall(rf"(?i)(?<![\w.\]])\[?{re.escape(alias)}\]?\.\[?(\w+)\]?", code)}
    if colonne_date:
        lues.setdefault(colonne_date.lower(), colonne_date)
    return {"table": table, "alias": alias, "expression": expression, "colonne_date": colonne_date,
            "colonnes": lues, "colonnes_sures": any(k != (colonne_date or "").lower() for k in lues)}


def _nom_sql(table: str) -> str:
    return ".".join(f"[{partie}]" for partie in table.split("."))


def conclure_index(a: dict, types: dict, index: list[dict]) -> list[tuple[str, str, str]]:
    """Cause de la lenteur, d'après l'analyse de la requête et le catalogue de la table.

    types : {colonne en minuscules: (nom exact, type SQL)}
    index : [{nom, genre, cles: [noms], incluses: [noms], filtre: texte ou "", desactive: bool}]
    Renvoie une liste de (constat, que faire, instruction SQL prête à copier ou "")."""
    expression, col = a["expression"], a["colonne_date"]
    if col is None:
        return [(f"date_heure est calculée ({expression[:70]}) : SQL Server évalue ce calcul sur toutes les "
                 f"lignes de la table avant de filtrer les dates, aucun index ne peut servir.",
                 "Dans sql/1_validations.sql, renvoyer la colonne telle quelle (exemple : v.MaDate AS date_heure). "
                 "Si la date est stockée en texte, la solution durable est une vraie colonne date-heure, remplie "
                 "par le chargement des validations, et indexée.", "")]
    nom_col, type_col = types.get(col.lower(), (col, ""))
    if type_col in TYPES_TEXTE:
        return [(f"{nom_col} est du texte ({type_col}) : pour comparer les dates, SQL Server convertit chaque ligne "
                 f"de la table ; l'index ne peut pas servir.",
                 "Solution durable : stocker la date dans une colonne datetime2, au chargement des validations, "
                 "l'indexer, et la renvoyer en date_heure dans sql/1_validations.sql.", "")]

    cles_cluster = next((ix["cles"] for ix in index if ix["genre"] == "CLUSTERED"), [])

    def manquantes(ix: dict) -> list[str]:
        if ix["genre"] == "CLUSTERED":  # l'index cluster EST la table : il contient toutes les colonnes
            return []
        presentes = {c.lower() for c in ix["cles"] + ix["incluses"] + cles_cluster}
        return sorted(types.get(c, (orig, ""))[0] for c, orig in a["colonnes"].items() if c not in presentes)

    actifs = [ix for ix in index if ix["cles"] and not ix["desactive"]]
    candidats = [ix for ix in actifs if ix["cles"][0].lower() == col.lower()]
    autres_colonnes = sorted(types.get(c, (orig, ""))[0] for c, orig in a["colonnes"].items() if c != col.lower())
    nom_index = re.sub(r"\W", "_", f"IX_{a['table'].split('.')[-1]}_{nom_col}")
    creation = (f"CREATE INDEX [{nom_index}] ON {_nom_sql(a['table'])} ([{nom_col}])"
                + (f"\n    INCLUDE ({', '.join(f'[{c}]' for c in autres_colonnes)})" if autres_colonnes else "") + ";")

    if not candidats:
        sur_une_date = [ix for ix in actifs if ix["cles"][0].lower() != col.lower()
                        and (types.get(ix["cles"][0].lower(), ("", ""))[1] in TYPES_DATE or "date" in ix["cles"][0].lower())]
        if sur_une_date:
            ix = sur_une_date[0]
            autre = ix["cles"][0]
            return [(f"La requête filtre sur {nom_col}, mais l'index {ix['nom']} commence par {autre} : ce n'est pas "
                     f"la même colonne, SQL Server lit donc toute la table.",
                     f"Si {autre} contient la même date-heure : dans sql/1_validations.sql, remplacer "
                     f"{a['alias']}.{nom_col} par {a['alias']}.{autre} (AS date_heure). Sinon, faire créer par "
                     f"l'administrateur un index sur {nom_col} :", creation)]
        return [(f"Aucun index ne commence par {nom_col}, la colonne sur laquelle la requête filtre les dates : "
                 f"SQL Server lit toute la table, historique compris.",
                 "Faire créer cet index par l'administrateur de la base :", creation)]

    couvrants = [ix for ix in candidats if not manquantes(ix)]
    if couvrants:
        ix = couvrants[0]
        if not a["colonnes_sures"]:
            constat = (f"L'index {ix['nom']} commence bien par {nom_col}. Les autres colonnes lues n'ont pas pu être "
                       f"repérées (les colonnes de la requête ne sont pas préfixées par l'alias de la table).")
        else:
            constat = f"L'index {ix['nom']} convient : il commence par {nom_col} et contient toutes les colonnes lues."
        if ix["filtre"]:
            constat += f" Il est filtré ({ix['filtre']}) : ce filtre doit correspondre à la condition de la requête."
        return [(constat,
                 "La lenteur vient d'ailleurs : statistiques à rafraîchir, index fragmenté ou serveur chargé. Dans SSMS, "
                 "le plan d'exécution réel de la requête (Ctrl+M) doit montrer un « Index Seek » sur cet index.",
                 f"UPDATE STATISTICS {_nom_sql(a['table'])};")]

    ix = min(candidats, key=lambda i: len(manquantes(i)))
    manque = manquantes(ix)
    incluses = list(dict.fromkeys(ix["incluses"] + manque))
    refonte = (f"CREATE INDEX [{ix['nom']}] ON {_nom_sql(a['table'])} ({', '.join(f'[{c}]' for c in ix['cles'])})"
               f"\n    INCLUDE ({', '.join(f'[{c}]' for c in incluses)})"
               + (f"\n    WHERE {ix['filtre']}" if ix["filtre"] else "")
               + "\n    WITH (DROP_EXISTING = ON);")
    return [(f"L'index {ix['nom']} commence bien par {nom_col}, mais il ne contient pas {', '.join(manque)} : pour "
             f"chaque validation, SQL Server devrait relire la ligne entière ; sur plusieurs semaines, il préfère "
             f"lire toute la table.",
             "Ajouter ces colonnes à l'index (à faire par l'administrateur de la base) :", refonte)]


def diagnostiquer_lenteur(source, p, b) -> None:
    """Explique pourquoi la requête des validations est lente, d'après la requête et les index de sa table."""
    from donnees import ErreurDonnees
    from parametres import FICHIERS_SQL
    generique = ("Dans SSMS, lancer la requête avec le plan d'exécution réel (Ctrl+M) : il doit montrer un « Index Seek ». "
                 "Un « Index Scan », un « Table Scan » ou un « Key Lookup » indiquent que l'index ne sert pas, ou ne "
                 "contient pas toutes les colonnes lues.")
    a = analyser_requete_validations(p.lire_sql("validations"))
    if a is None:
        b.precision(f"Diagnostic automatique impossible : forme de {FICHIERS_SQL['validations']} non reconnue.", generique)
        return
    try:
        cols = source._executer(
            "diagnostic_colonnes",
            "SELECT c.name AS colonne, TYPE_NAME(c.user_type_id) AS type_sql, o.type AS genre_objet\n"
            "FROM sys.columns AS c JOIN sys.objects AS o ON o.object_id = c.object_id\n"
            "WHERE c.object_id = OBJECT_ID(?)", [a["table"]])
        idx = source._executer(
            "diagnostic_index",
            "SELECT i.name AS nom, i.type_desc AS genre, i.is_disabled AS desactive, i.filter_definition AS filtre,\n"
            "       ic.key_ordinal AS rang, ic.is_included_column AS incluse, c.name AS colonne\n"
            "FROM sys.indexes AS i\n"
            "JOIN sys.index_columns AS ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id\n"
            "JOIN sys.columns AS c ON c.object_id = ic.object_id AND c.column_id = ic.column_id\n"
            "WHERE i.object_id = OBJECT_ID(?) AND i.type IN (1, 2)", [a["table"]])
    except ErreurDonnees as e:
        b.precision(f"Diagnostic automatique impossible : {e.detail}", generique)
        return
    if cols.empty:
        b.precision(f"Diagnostic automatique impossible : la description de {a['table']} n'est pas lisible "
                    f"(vue, synonyme, autre base, ou droits du compte de lecture).", generique)
        return
    if str(cols["genre_objet"].iloc[0]).strip().upper() == "V":
        b.precision(f"{a['table']} est une vue : les index sont sur les tables qu'elle lit, le diagnostic automatique "
                    f"ne les voit pas.", generique)
        return
    types = {str(r.colonne).lower(): (str(r.colonne), str(r.type_sql).lower()) for r in cols.itertuples(index=False)}
    index = {}
    for r in idx.sort_values(["nom", "rang"]).itertuples(index=False) if not idx.empty else []:
        ix = index.setdefault(r.nom, {"nom": r.nom, "genre": str(r.genre), "cles": [], "incluses": [],
                                      "filtre": r.filtre if isinstance(r.filtre, str) else "",
                                      "desactive": bool(r.desactive)})
        (ix["incluses"] if bool(r.incluse) else ix["cles"]).append(str(r.colonne))
    for constat, conseil, sql in conclure_index(a, types, list(index.values())):
        b.precision(constat, conseil, sql)


def lister_colonnes(source) -> int:
    bandeau("COLONNES DES TABLES")
    marques = ", ".join("?" * len(TABLES))
    sql = ("SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
           f"WHERE TABLE_NAME IN ({marques}) ORDER BY TABLE_NAME, ORDINAL_POSITION")
    df = source._executer("colonnes", sql, list(TABLES))
    if df.empty:
        print(f"   {AV} Aucune des tables {', '.join(TABLES)} n'est visible avec ce compte, dans cette base.")
        return 1
    for (schema, table), d in df.groupby(["TABLE_SCHEMA", "TABLE_NAME"], sort=False):
        print(f"\n   {schema}.{table}")
        for col, typ in zip(d["COLUMN_NAME"], d["DATA_TYPE"]):
            print(f"      - {col:<36} {typ}")
    print()
    return 0


def probleme_encodage(chemin: Path) -> str:
    """Streamlit lit lui-même .streamlit/config.toml et .streamlit/secrets.toml, avec un lecteur qui refuse un
    fichier commençant par un BOM (caractère invisible que certains éditeurs mettent en tête) ou écrit en UTF-16."""
    try:
        debut = chemin.read_bytes()[:3]
    except OSError:
        return ""
    if debut.startswith(b"\xef\xbb\xbf"):
        return "enregistré en « UTF-8 avec BOM »"
    if debut.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "enregistré en UTF-16 (« Unicode »)"
    return ""


CONSEIL_ENCODAGE = ("Streamlit ne peut pas le lire (message « Failed to load … » au démarrage). Le réenregistrer en "
                    "UTF-8 sans BOM : Bloc-notes, Enregistrer sous, Codage « UTF-8 » ; Notepad++, Encodage, « UTF-8 » ; "
                    "VS Code, clic sur l'encodage en bas à droite, « Save with Encoding », « UTF-8 ».")


def verifier_encodages(b: "Bilan", fichiers) -> None:
    for f in fichiers:
        probleme = probleme_encodage(f)
        if probleme:
            b.av(f"{f} : {probleme}", CONSEIL_ENCODAGE)


def verifier_admin() -> int:
    """Service de la page d'admin : identifiants, droits du compte SQL (lire, ajouter, modifier, jamais supprimer),
    journal des modifications, liste des gares, dossier des images et fichier des réglages du tableau de bord."""
    import os
    import tempfile
    from admin_evenements import LOGO_BLANC, LOGO_COULEURS, TABLE, TABLE_JOURNAL, BaseAdmin, lire_reglages_admin
    from donnees import ErreurDonnees
    from parametres import (FICHIER_REGLAGES_TDB, ErreurParametres, charger_parametres, lire_reglages_tdb,
                            probleme_version_streamlit)

    bandeau("VÉRIFICATION — Page d'admin des événements")
    b = Bilan()
    print("\n[1/5] Identifiants de la page d'admin")
    if probleme_version_streamlit():
        b.ko(probleme_version_streamlit())
    try:
        p = charger_parametres(identifiants=False, reglages_tdb=False)
        r = lire_reglages_admin()
    except ErreurParametres as e:
        b.ko(str(e))
        return fin(b, "le service frequentation-gares-admin")
    b.ok(f"{r.fichier} lu : compte(s) {', '.join(r.comptes)} ; SQL {r.connexion.get('utilisateur')} sur "
         f"{r.connexion.get('serveur')} / {r.connexion.get('base')}")
    verifier_encodages(b, (r.fichier, Path.cwd() / ".streamlit" / "config.toml"))
    if os.name == "posix" and r.fichier.stat().st_mode & 0o077:
        b.av(f"{r.fichier} est lisible par d'autres comptes que celui du service",
             f"chmod 600 {r.fichier} (propriétaire : le compte du service d'admin).")
    for logo in (LOGO_BLANC, LOGO_COULEURS):
        if logo.is_file():
            b.ok(f"logo du projet : assets/{logo.name}")
        else:
            b.av(f"logo introuvable : {logo}", f"Copier assets/{logo.name} depuis le paquet du projet.")

    print("\n[2/5] Compte SQL de la page d'admin")
    base = BaseAdmin(r.connexion, f"{r.fichier} (section [sqlserver_admin])")
    try:
        d = base.lire("SELECT SUSER_SNAME() AS compte, DB_NAME() AS base, "
                      "HAS_PERMS_BY_NAME(?, 'OBJECT', 'SELECT') AS lire, HAS_PERMS_BY_NAME(?, 'OBJECT', 'INSERT') AS ajouter, "
                      "HAS_PERMS_BY_NAME(?, 'OBJECT', 'UPDATE') AS modifier, HAS_PERMS_BY_NAME(?, 'OBJECT', 'DELETE') AS supprimer, "
                      "HAS_PERMS_BY_NAME(?, 'OBJECT', 'SELECT') AS lire_journal, "
                      "OBJECT_ID(N'dbo.trg_ref_evenements_journal', N'TR') AS declencheur, "
                      "IS_SRVROLEMEMBER('sysadmin') AS sysadmin, IS_MEMBER('db_owner') AS proprietaire",
                      [TABLE] * 4 + [TABLE_JOURNAL]).iloc[0]
    except ErreurDonnees as e:
        b.ko(f"{e.titre} : {e.detail}", e.conseil)
        return fin(b, "le service frequentation-gares-admin")
    b.ok(f"connecté : compte {d['compte']}, base {d['base']}")
    if str(d["compte"]).lower() == "tdb_lecture":
        b.ko("[sqlserver_admin] utilise tdb_lecture, le compte en lecture seule du tableau de bord : toute écriture "
             "lui est refusée, exprès", "Mettre le compte tdb_evenements dans [sqlserver_admin].")
    if d["sysadmin"] == 1 or d["proprietaire"] == 1:
        b.ko("le compte de la page d'admin a tous les droits (sysadmin ou db_owner)",
             "Utiliser le compte limité tdb_evenements (outils/table_ref_evenements.sql, bloc 5 bis).")
    manquants = [quoi for quoi, cle in (("lire", "lire"), ("ajouter", "ajouter"), ("modifier", "modifier")) if d[cle] != 1]
    if manquants:
        b.ko(f"droit(s) manquant(s) sur {TABLE} : {', '.join(manquants)}",
             f"Un administrateur exécute outils/table_ref_evenements.sql dans la base {d['base']}, après la création "
             "du compte tdb_evenements (lancé avant, il ne peut pas lui donner ses droits : le relancer).")
    else:
        b.ok(f"{TABLE} : lire, ajouter, modifier")
    if d["supprimer"] == 1:
        b.ko(f"le compte peut SUPPRIMER des lignes de {TABLE}",
             "Retirer ce droit : outils/table_ref_evenements.sql (bloc 5 bis) pose DENY DELETE.")
    else:
        b.ok("suppression interdite (la page masque, elle n'efface jamais)")
    if d["declencheur"] is None or d["lire_journal"] != 1:
        b.av("journal des modifications absent ou illisible",
             "Exécuter outils/table_ref_evenements.sql (blocs 4 bis et 5 bis).")
    else:
        b.ok("journal des modifications en place")
    try:  # contrôle des horaires dans la base : fin de service jusqu'à 06h le lendemain (30) depuis la v7.3
        regle = base.lire("SELECT definition FROM sys.check_constraints WHERE name = N'ck_ref_evenements_heures' "
                          "AND parent_object_id = OBJECT_ID(?)", [TABLE])
    except ErreurDonnees:
        regle = None  # lecture du catalogue refusée à ce compte : rien à conclure
    if regle is not None and len(regle) and "<=(30)" not in str(regle.iloc[0, 0]):
        b.av("la base limite encore la fin de service d'un événement à 04h le lendemain (06h attendu)",
             f"Un administrateur relance outils/table_ref_evenements.sql dans la base {d['base']} (sans danger).")
    elif regle is not None and len(regle):
        b.ok("horaires des événements : fin de service jusqu'à 06h le lendemain")

    print("\n[3/5] Événements")
    try:
        evts = base.evenements()
        b.ok(f"{len(evts)} événement(s) dans {TABLE} ({sum(not e['actif'] for e in evts)} masqué(s))")
    except ErreurDonnees as e:
        b.ko(f"{e.titre} : {e.detail}", e.conseil)

    print("\n[4/5] Liste des gares (sql/3_gares.sql, avec le compte de la page d'admin)")
    try:
        gares = base.gares(p)
        b.ok(f"{len(gares)} gare(s) : {', '.join(gares[:6])}{'…' if len(gares) > 6 else ''}")
    except ErreurDonnees as e:
        b.ko(f"{e.titre} : {e.detail}", "Donner au compte tdb_evenements le droit de lire la table des gares "
             "(outils/table_ref_evenements.sql, bloc 5 bis).")

    print("\n[5/5] Dossier des images")
    dossier = p.dossier_images_serveur
    if dossier is None:
        b.av("[evenements] dossier_images est vide dans parametres.toml : la page n'acceptera pas d'image",
             'Y écrire le dossier des images, par exemple "/var/lib/frequentation-gares/evenements".')
    elif not dossier.is_dir():
        b.ko(f"dossier des images introuvable : {dossier}", "Le créer : sudo scripts_linux/4_demarrage_automatique.sh admin")
    else:
        try:
            with tempfile.NamedTemporaryFile(dir=dossier, prefix=".essai_"):
                pass
            b.ok(f"{dossier} : le service peut y écrire")
        except OSError as e:
            b.ko(f"{dossier} : écriture refusée au compte du service ({e.strerror})",
                 "Propriétaire du dossier : le compte du service d'admin (chown).")
        if dossier.resolve().is_relative_to(Path(__file__).resolve().parent):
            b.av("le dossier des images est dans le dossier du projet",
                 "Un déploiement par Git peut effacer les images ajoutées. Préférer /var/lib/frequentation-gares/evenements.")
        if os.name == "posix" and (dossier.stat().st_mode & 0o005) != 0o005:
            b.av("le dossier des images n'est pas lisible par les autres comptes",
                 "Le tableau de bord, qui tourne sous un autre compte, doit pouvoir lire les images : chmod 755.")
        fichier = dossier / FICHIER_REGLAGES_TDB
        valeurs, version, avertissements = lire_reglages_tdb(p)
        if not fichier.is_file():
            b.ok(f"réglages du tableau de bord : aucun pour l'instant ({FICHIER_REGLAGES_TDB} sera créé au premier "
                 "enregistrement de la page « Réglages du tableau de bord »)")
        else:
            b.ok(f"réglages du tableau de bord : {len(valeurs)} réglé(s) dans la page d'admin (version {version})")
            for a in avertissements:
                b.av(a, "Le tableau de bord garde la valeur de parametres.toml : refaire le réglage dans la page d'admin.")
            if os.name == "posix" and (fichier.stat().st_mode & 0o004) != 0o004:
                b.av(f"{fichier} n'est pas lisible par les autres comptes",
                     f"Le tableau de bord doit pouvoir le lire : chmod 644 {fichier}.")
    return fin(b, "le service frequentation-gares-admin")


def main(args: list[str]) -> int:
    if "--admin" in args:
        return verifier_admin()
    from donnees import DOSSIER_IMAGES_EVENEMENTS, ErreurDonnees, SourceSQL, chronometrer, image_evenement
    from parametres import FICHIERS_SQL, ErreurParametres, charger_parametres, probleme_version_streamlit

    bandeau("VÉRIFICATION — Tableau de bord Fréquentation des gares")
    b = Bilan()

    # ── 1. Réglages ──
    print("\n[1/8] Réglages")
    if probleme_version_streamlit():
        b.ko(probleme_version_streamlit())
    try:
        p = charger_parametres()
    except ErreurParametres as e:
        b.ko(str(e))
        return fin(b)
    b.ok(f"parametres.toml lu (mode : {p.mode})")
    for a in p.avertissements:
        b.av(a)
    if p.reglages_tdb:
        from parametres import REGLAGES_TDB, texte_reglage
        b.ok("réglés dans la page d'admin (ils remplacent parametres.toml) : "
             + " ; ".join(f"{REGLAGES_TDB[c].libelle} = {texte_reglage(c, v)}" for c, v in p.reglages_tdb.items()))
    if p.mode != "reel":
        b.av("Mode démonstration : les requêtes SQL sont vérifiées quand même, avec .streamlit/secrets.toml.",
             'Pour afficher les vraies données, mettre mode = "reel" dans parametres.toml.')
        from parametres import FICHIER_SECRETS, _lire_toml, lire_texte
        if FICHIER_SECRETS.exists():
            p.connexion = dict(_lire_toml(lire_texte(FICHIER_SECRETS)).get("sqlserver", {}))
    try:
        p.chaine_connexion()
        b.ok(f".streamlit/secrets.toml lu ({p.description_connexion()})")
    except ErreurParametres as e:
        b.ko(str(e), "Copier .streamlit/secrets.toml.exemple en secrets.toml et le remplir.")
        return fin(b)
    from parametres import FICHIER_SECRETS
    verifier_encodages(b, (Path(__file__).resolve().parent / ".streamlit" / "config.toml", FICHIER_SECRETS))

    # ── 2. Pilote ODBC ──
    print("\n[2/8] Pilote ODBC")
    try:
        import pyodbc
    except ImportError:
        b.ko("Le module pyodbc n'est pas installé.", "Relancer scripts\\2_installer_sur_le_serveur.bat.")
        return fin(b)
    pilote = p.connexion.get("pilote", "ODBC Driver 17 for SQL Server")
    pilotes = pyodbc.drivers()
    if pilote in pilotes:
        b.ok(f"« {pilote} » est installé")
    else:
        b.ko(f"« {pilote} » n'est pas installé sur ce serveur.",
             f"Pilotes présents : {', '.join(pilotes) or 'aucun'}. Corriger « pilote » dans secrets.toml "
             "ou installer le pilote Microsoft ODBC pour SQL Server.")
        return fin(b)

    # ── 3. Connexion ──
    print("\n[3/8] Connexion à SQL Server")
    source = SourceSQL(p)
    try:
        df, duree = chronometrer(source._executer, "connexion",
                                 "SELECT @@SERVERNAME AS serveur, DB_NAME() AS base, "
                                 "CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(32)) AS version, GETDATE() AS heure")
    except ErreurDonnees as e:
        b.ko(f"{e.titre} : {e.detail}", e.conseil)
        return fin(b)
    r = df.iloc[0]
    b.ok(f"Connecté à {r['serveur']} / {r['base']} (SQL Server {r['version']}) en {duree:.1f} s")
    heure_sql = r["heure"].to_pydatetime() if hasattr(r["heure"], "to_pydatetime") else r["heure"]
    ecart = abs((datetime.now() - heure_sql).total_seconds())
    if ecart > 120:
        b.av(f"Les horloges du serveur d'application et de SQL Server diffèrent de {ecart / 60:.0f} min.",
             "Les mentions « en retard » en dépendent : régler l'heure des serveurs.")

    if "--colonnes" in args:
        return lister_colonnes(source)

    # ── 4. Gares ──
    print(f"\n[4/8] Gares ({FICHIERS_SQL['gares']})")
    try:
        gares, duree = chronometrer(source.gares)
    except ErreurDonnees as e:
        b.ko(f"{e.titre} : {e.detail}", e.conseil or "Lancer « python verifier_installation.py --colonnes » pour voir les colonnes.")
        gares = None
    if gares is not None:
        if gares.empty:
            b.ko("La requête ne renvoie aucune gare.")
        else:
            noms = list(gares["gare"])
            b.ok(f"{len(noms)} gares : {', '.join(noms[:8])}{' …' if len(noms) > 8 else ''}")
            if gares["ordre"].isna().all():
                b.ok("ordre d'affichage : celui des lignes renvoyées (pas de colonne « ordre »)")
            if gares["zone"].notna().any():
                b.ok(f"zones lues dans la requête : {', '.join(sorted(set(gares['zone'].dropna().astype(str))))}")
            for z, lst in p.zones.items():
                inconnues = [g for g in lst if g not in noms]
                if inconnues:
                    b.av(f"parametres.toml, zone « {z} » : gare(s) inconnue(s) {', '.join(inconnues)}",
                         "Écrire les noms exactement comme dans la liste ci-dessus.")

    # ── 5. Validations ──
    print(f"\n[5/8] Validations ({FICHIERS_SQL['validations']})")
    maint = datetime.now().replace(microsecond=0)
    minuit = maint.replace(hour=0, minute=0, second=0)
    try:
        der, duree = chronometrer(source.derniere_validation, minuit - timedelta(days=3), maint + timedelta(hours=1))
        b.ok(f"requête valide ({duree:.1f} s)")
        if der is None:
            b.av("Aucune validation sur les 3 derniers jours.",
                 "Vérifier le filtre de la requête (état « ok ») et que le chargement des validations tourne.")
        else:
            retard = (maint - der).total_seconds() / 60
            msg = f"dernière validation : {der:%d/%m/%Y %H:%M:%S} (il y a {retard:.0f} min)"
            (b.ok if retard <= 90 else b.av)(msg)
        jour, duree = chronometrer(source.fenetres, [("jour", minuit, maint + timedelta(seconds=1))])
        e, s = jour.loc[jour["sens"] == "E", "nb"].sum(), jour.loc[jour["sens"] == "S", "nb"].sum()
        b.ok(f"aujourd'hui : {nb(e)} entrées, {nb(s)} sorties ({duree:.1f} s)")
        if e > 0 and s == 0:
            b.av("Aucune sortie comptée.", "Vérifier la valeur des sorties dans le CASE de la colonne « sens ».")
        if s > 0 and e == 0:
            b.av("Aucune entrée comptée.", "Vérifier la valeur des entrées dans le CASE de la colonne « sens ».")
        if gares is not None and not jour.empty:
            hors_liste = sorted(set(jour["gare"]) - set(gares["gare"]))
            if hors_liste:
                b.av(f"Gares présentes dans les validations mais absentes de la liste des gares : {', '.join(hors_liste[:10])}",
                     "Vérifier la jointure avec Ref_Gares (code de gare) ou compléter Ref_Gares.")
        semaines, duree = chronometrer(source.horaire, minuit - timedelta(days=7 * p.semaines_reference), minuit)
        jours = semaines["jour"].nunique() if not semaines.empty else 0
        b.ok(f"historique des {p.semaines_reference} dernières semaines : {jours} jour(s) avec des validations ({duree:.1f} s)")
        if duree > SEUIL_LENT:
            b.av(f"Requête lente ({duree:.1f} s pour {p.semaines_reference} semaines) : SQL Server lit sans doute "
                 f"toute la table au lieu de se servir d'un index sur la date. Diagnostic :")
            diagnostiquer_lenteur(source, p, b)
        an = maint.replace(year=maint.year - 1)
        un_an, _ = chronometrer(source.journalier, an - timedelta(days=1), an + timedelta(days=1))
        (b.ok if not un_an.empty else b.av)(
            f"historique de l'an dernier ({an:%d/%m/%Y}) : {'présent' if not un_an.empty else 'absent'}"
            + ("" if not un_an.empty else " — les comparaisons avec 2025 seront masquées"))
    except ErreurDonnees as e:
        b.ko(f"{e.titre} : {e.detail}", e.conseil or "Lancer « python verifier_installation.py --colonnes ».")

    # ── 6. Prévisions ──
    print(f"\n[6/8] Prévisions ({FICHIERS_SQL['previsions']})")
    try:
        prev, duree = chronometrer(source.previsions, minuit, minuit + timedelta(days=2))
        b.ok(f"requête valide ({duree:.1f} s)")
        if prev.empty:
            b.av("Aucune prévision pour aujourd'hui et demain.",
                 "Le bloc « Prévision » affichera « Aucune prévision ». Vérifier que la table couvre cette période.")
        else:
            b.ok(f"{len(prev)} lignes pour aujourd'hui et demain, de {prev['date_heure'].min():%d/%m %Hh} "
                 f"à {prev['date_heure'].max():%d/%m %Hh}")
            doublons = prev.duplicated(["date_heure", "gare", "sens"]).sum()
            if doublons:
                b.av(f"{doublons} prévisions en double (même heure, même gare, même sens).",
                     "La table garde sans doute plusieurs exécutions du modèle : ne garder que la dernière dans la requête.")
            if prev["nb_bas"].isna().all():
                b.ok("pas de colonnes nb_bas / nb_haut : le graphique n'aura pas de bande d'intervalle")
            sans_sortie = not (prev["sens"] == "S").any()
            if sans_sortie:
                b.ok("prévisions des entrées seulement (suffisant pour la page)")
    except ErreurDonnees as e:
        b.ko(f"{e.titre} : {e.detail}", e.conseil)

    # ── 7. GTFS ──
    print(f"\n[7/8] Horaires GTFS ({FICHIERS_SQL['gtfs']})")
    try:
        from gtfs import circulations, construire_reseau
        jour = maint.date()
        gt, duree = chronometrer(source.gtfs, jour)
        if gt.empty:
            b.av(f"Aucun horaire GTFS pour le {jour:%d/%m/%Y}.",
                 "Vérifier les dates et jours actifs de calendar (et calendar_dates s'il y a des exceptions).")
        else:
            b.ok(f"{gt['trip_id'].nunique()} circulations, {len(gt)} passages en gare ({duree:.1f} s)")
            if gares is not None and not gares.empty:
                reseau = construire_reseau(gares, gt)
                d = circulations(gt.assign(service_date=jour), maint, reseau)
                (b.ok if reseau["geo"] else b.av)(
                    "ligne tracée avec les coordonnées des gares" if reseau["geo"] else
                    "aucune coordonnée de gare : la carte garde le tracé dessiné (positions approximatives)")
                if d["non_associes"]:
                    b.av(f"Arrêts GTFS non reconnus dans Ref_Gares : {', '.join(d['non_associes'][:8])}",
                         "Ces arrêts sont ignorés. Harmoniser les noms ou compléter les coordonnées de Ref_Gares.")
                b.ok(f"en ce moment : {len(d['trains'])} train(s) en ligne selon les horaires")
    except ErreurDonnees as e:
        b.ko(f"{e.titre} : {e.detail}", e.conseil or "Vérifier [sqlserver_gtfs] dans .streamlit/secrets.toml.")

    # ── 8. Événements ──
    print(f"\n[8/8] Événements ({FICHIERS_SQL['evenements']})")
    if not p.evt_afficher:
        b.ok("onglet des événements désactivé ([evenements] afficher = false) : rien à vérifier")
        return fin(b)
    serveur_images = p.dossier_images_serveur
    if serveur_images is None:
        b.ok("images des événements : assets/evenements/ seulement ([evenements] dossier_images vide ; "
             "la page d'admin n'accepte alors pas d'image)")
    elif not serveur_images.is_dir():
        b.av(f"dossier des images introuvable : {serveur_images} (normal tant que la page d'admin n'est pas "
             "installée : les images sont alors lues dans assets/evenements/)",
             "Avec la page d'admin : sudo scripts_linux/4_demarrage_automatique.sh admin le crée. Sinon, mettre "
             '[evenements] dossier_images = "" dans parametres.toml.')
    else:
        b.ok(f"dossier des images : {serveur_images} ({sum(1 for f in serveur_images.iterdir() if f.is_file())} "
             "fichier(s)), puis assets/evenements/")
        if serveur_images.resolve().is_relative_to(Path(__file__).resolve().parent):
            b.av("le dossier des images est dans le dossier du projet",
                 "Un déploiement par Git (nouveau clone, git clean) peut effacer les images ajoutées par la page "
                 "d'admin, et le service d'admin doit alors pouvoir écrire dans le dossier du code. Préférer un "
                 "dossier à part, par exemple /var/lib/frequentation-gares/evenements.")
    try:
        jour = maint.date()
        evts, duree = chronometrer(source.evenements, jour - timedelta(days=365), jour + timedelta(days=365))
        b.ok(f"table lue ({duree:.1f} s) : {len(evts)} événement(s) actif(s) entre il y a un an et dans un an")
        for e in evts.itertuples(index=False):
            horaires = (f"service {int(e.heure_ouverture):02d}h–{int(e.heure_fermeture) % 24:02d}h"
                        + (" le lendemain" if e.heure_fermeture > 24 else "")
                        if e.heure_ouverture == e.heure_ouverture and e.heure_fermeture == e.heure_fermeture else "horaires habituels")
            images = []
            for quoi, nom in (("bannière", e.image), ("emblème", e.embleme)):
                chemin, probleme = image_evenement(nom, serveur_images)
                if chemin is not None:
                    images.append(f"{quoi} {chemin.name}"
                                  + (" (assets)" if chemin.parent == DOSSIER_IMAGES_EVENEMENTS.resolve() else ""))
                elif probleme:
                    b.av(f"{e.code} — {quoi} non affichée : {probleme}",
                         "L'ajouter avec la page d'admin, ou déposer le fichier dans le dossier des images, ou "
                         "corriger le nom dans la table (colonne fichier_banniere ou fichier_embleme).")
            print(f"      · {e.code} — {e.libelle} : {e.date_debut:%d/%m/%Y} → {e.date_fin:%d/%m/%Y} · {horaires}"
                  f" · {', '.join(images) if images else 'sans image (bannière habituelle)'}")
        # Un jour, un événement : le tableau de bord n'en met qu'un en avant, et le pipeline de
        # prévision refuse deux coefficients le même jour (les fêtes religieuses n'y entrent pas).
        plus_tardif = None
        for e in sorted((e for e in evts.itertuples(index=False) if e.categorie != "religieux"),
                        key=lambda e: (e.date_debut, e.date_fin)):
            if plus_tardif is not None and e.date_debut <= plus_tardif.date_fin:
                b.av(f"{plus_tardif.code} et {e.code} se chevauchent (à partir du {e.date_debut:%d/%m/%Y})",
                     "Le tableau de bord n'en met qu'un en avant, et le pipeline de prévision s'arrêtera "
                     "(un jour, un coefficient). Corriger les dates, ou mettre prevision = 0 sur l'un des deux.")
            if plus_tardif is None or e.date_fin > plus_tardif.date_fin:
                plus_tardif = e
        if gares is not None and not gares.empty:
            connues = {str(g).strip().lower() for g in gares["gare"]}
            inconnues = sorted({g.strip() for x in evts["gares"] for g in str(x).replace(",", ";").split(";")
                                if g.strip() and g.strip().lower() not in connues})
            if inconnues:
                b.av(f"Gares de « gares_concernees » absentes de Ref_Gares : {', '.join(inconnues)}",
                     "Écrire les noms exactement comme dans Ref_Gares, séparés par « ; ».")
    except ErreurDonnees as e:
        b.ko(f"{e.titre} : {e.detail}",
             e.conseil or "Créer ou mettre à jour la table avec outils/table_ref_evenements.sql (droit SELECT du compte tdb_lecture compris).")
    return fin(b)


def fin(b: Bilan, quoi_lancer: str = "scripts\\3_lancer.bat") -> int:
    print()
    print("=" * LARGEUR)
    if b.erreurs:
        print(f"  RÉSULTAT : {KO} {b.erreurs} problème(s) à corriger" + (f", {b.alertes} alerte(s)" if b.alertes else ""))
    elif b.alertes:
        print(f"  RÉSULTAT : {OK} prêt, avec {b.alertes} alerte(s) à lire ci-dessus")
    else:
        print(f"  RÉSULTAT : {OK} tout est prêt — lancer {quoi_lancer}")
    print("=" * LARGEUR)
    return 1 if b.erreurs else 0


def run_verification(args: list[str] | None = None) -> int:
    return main(list(sys.argv[1:] if args is None else args))


if __name__ == "__main__":
    sys.exit(run_verification())
