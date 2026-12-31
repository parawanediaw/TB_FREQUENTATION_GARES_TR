-- ═══════════════════════════════════════════════════════════════════════════
--  5. ÉVÉNEMENTS : une ligne par événement (JOJ, festival, match, Magal…)
-- ═══════════════════════════════════════════════════════════════════════════
--  La table se crée une seule fois avec outils/table_ref_evenements.sql.
--  On y ajoute un événement avec la page d'admin (admin_evenements.py) ou SSMS :
--  l'onglet de l'événement, son image et ses horaires apparaissent alors seuls
--  dans le tableau de bord (10 min au plus).
--  Les images ne sont pas dans la base : ce sont des fichiers (dossier des images
--  du serveur, puis assets/evenements/) ; la table ne donne que leur nom.
--
--  Colonnes à renvoyer (alias AS) :
--    code         identifiant court de l'événement (ex. JOJ2026)
--    libelle      nom affiché (ex. JOJ Dakar 2026)
--    date_debut   premier jour (date)
--    date_fin     dernier jour, compris (date)
--
--  Colonnes facultatives :
--    libelle_court      nom court, pour le menu et les pastilles (ex. JOJ)
--    categorie          sport, culture, religieux ou autre (choisit le pictogramme)
--    gares              gares du site de l'événement, séparées par « ; » (vide = tout le réseau)
--    heure_ouverture    horaires du service pendant l'événement, en heures entières
--    heure_fermeture    (24 = minuit) ; vides = horaires habituels
--    objectif           voyageurs (entrées) attendus sur toute la durée
--    image              nom du fichier de la bannière (PNG ou JPEG)
--    embleme            nom du fichier du petit logo (PNG)
--
--  Règles : une seule instruction SELECT, sans ORDER BY, sans WITH, sans « ; ».
--  L'application ne lit que les événements proches de la date du jour.
--  Les noms de colonnes de droite sont ceux de outils/table_ref_evenements.sql.
-- ═══════════════════════════════════════════════════════════════════════════
SELECT
    e.code_evenement     AS code,
    e.libelle            AS libelle,
    e.libelle_court      AS libelle_court,
    e.categorie          AS categorie,
    e.date_debut         AS date_debut,
    e.date_fin           AS date_fin,
    e.gares_concernees   AS gares,
    e.heure_ouverture    AS heure_ouverture,
    e.heure_fermeture    AS heure_fermeture,
    e.objectif_voyageurs AS objectif,
    e.fichier_banniere   AS image,
    e.fichier_embleme    AS embleme
FROM dbo.ref_evenements AS e
WHERE e.actif = 1
