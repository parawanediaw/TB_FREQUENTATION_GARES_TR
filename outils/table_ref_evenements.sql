/* ═══════════════════════════════════════════════════════════════════════════
   TABLE DES ÉVÉNEMENTS — tableau de bord « Fréquentation des gares »
                          et pipeline de prévision
   ═══════════════════════════════════════════════════════════════════════════
   À exécuter par un administrateur, dans SSMS, sur la base des validations :
   la choisir AVANT d'exécuter (liste « Bases de données disponibles » de
   SSMS) ; le script la nomme dans ses messages. Sans danger si on le relance :
     - la table n'existe pas  → elle est créée ;
     - elle existe (première version, images dans la base) → seules les
       colonnes manquantes sont ajoutées, rien n'est effacé sans vérification.
   Si la table est créée ailleurs, choisir cette base et mettre connexion =
   "previsions" dans la section [evenements] de parametres.toml.

   Qui lit la table :
     - le tableau de bord (compte tdb_lecture) : bannière, onglet, horaires ;
     - le pipeline de prévision : effet de l'événement sur les prévisions
       (section table_evenements de sa configuration).
   Qui l'écrit : la page d'admin (admin_evenements.py, compte tdb_evenements,
   sans droit de suppression), ou un administrateur avec SSMS. Chaque
   modification est notée dans dbo.ref_evenements_journal (bloc 4 bis).

   LES IMAGES NE SONT PAS DANS LA BASE. Ce sont des fichiers : ceux ajoutés
   par la page d'admin sont dans le dossier des images du serveur ([evenements]
   dossier_images de parametres.toml), ceux livrés avec le code dans
   assets/evenements/. La table ne contient que leur nom (ex.
   joj2026_banniere.png). Nom de fichier : lettres sans accent, chiffres,
   « - », « _ » et « . », sans dossier.
   ═══════════════════════════════════════════════════════════════════════════ */
-- La base n'est pas écrite ici : c'est celle choisie dans SSMS (celle de [sqlserver] et de [sqlserver_admin]).
IF DB_NAME() IN (N'master', N'model', N'msdb', N'tempdb')
BEGIN
    RAISERROR(N'Base système sélectionnée : choisir d''abord la base de la table dans SSMS, puis relancer le script.', 16, 1);
    SET NOEXEC ON;   -- la suite du script n'est pas exécutée
END
ELSE
    PRINT N'Base utilisée : ' + DB_NAME();
GO

/* ── 1. Création (nouvelle installation) ─────────────────────────────────── */
IF OBJECT_ID(N'dbo.ref_evenements', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.ref_evenements (
        code_evenement          varchar(30)    NOT NULL,   -- identifiant court, sans espace : JOJ2026, FDM2027…
        libelle                 nvarchar(80)   NOT NULL,   -- nom affiché : JOJ Dakar 2026
        libelle_court           nvarchar(20)   NULL,       -- nom court (menu, pastilles) : JOJ
        categorie               varchar(20)    NOT NULL    -- sport, culture, religieux, autre
                                CONSTRAINT df_ref_evenements_categorie DEFAULT ('autre'),
        date_debut              date           NOT NULL,   -- premier jour
        date_fin                date           NOT NULL,   -- dernier jour (compris)
        gares_concernees        nvarchar(400)  NULL,       -- gares du site, séparées par « ; » (vide = tout le réseau)
        heure_ouverture         tinyint        NULL,       -- horaires du service pendant l'événement (heures entières) ;
        heure_fermeture         tinyint        NULL,       -- 24 = minuit, 26 = 02h le lendemain (30 au plus = 06h) ;
                                                           -- vides = horaires habituels
        objectif_voyageurs      int            NULL,       -- entrées attendues sur toute la durée (vide = aucun objectif)
        -- Images : NOMS de fichiers (dossier des images du serveur, ou assets/evenements/)
        fichier_banniere        nvarchar(100)  NULL,       -- PNG ou JPEG, environ 820 × 220 px, fond transparent conseillé
        fichier_embleme         nvarchar(100)  NULL,       -- PNG à fond transparent, en blanc (affiché sur le bordeaux), ~170 × 240 px
        -- Prévision (pipeline de prévision) : tout est facultatif
        prevision               bit            NULL,       -- 1 = pris en compte, 0 = ignoré ; vide = oui, sauf catégorie religieux
        type_prevision          nvarchar(30)   NULL,       -- famille d'événements comparables (vide = la catégorie) : match, concert…
        analogue                nvarchar(30)   NULL,       -- famille dont l'effet moyen mesuré sert de point de départ
        coefficient_validations decimal(4, 2)  NULL,       -- effet attendu sur les validations : 1.30 = +30 % (vide = mesuré)
        coefficient_ventes      decimal(4, 2)  NULL,       -- effet attendu sur les ventes
        actif                   bit            NOT NULL    -- 0 = masqué, sans le supprimer
                                CONSTRAINT df_ref_evenements_actif DEFAULT (1),
        date_maj                datetime2(0)   NOT NULL    -- dernière modification (tenue à jour par le déclencheur ci-dessous)
                                CONSTRAINT df_ref_evenements_maj DEFAULT (SYSDATETIME()),
        CONSTRAINT pk_ref_evenements PRIMARY KEY (code_evenement),
        CONSTRAINT ck_ref_evenements_dates  CHECK (date_fin >= date_debut),
        CONSTRAINT ck_ref_evenements_heures CHECK (heure_ouverture BETWEEN 0 AND 23 AND heure_fermeture BETWEEN 1 AND 30
                                                   AND heure_fermeture > heure_ouverture
                                                   OR heure_ouverture IS NULL OR heure_fermeture IS NULL),
        CONSTRAINT ck_ref_evenements_objectif CHECK (objectif_voyageurs IS NULL OR objectif_voyageurs >= 0)
    );
    PRINT N'Table dbo.ref_evenements créée.';
END
GO

/* ── 2. Mise à jour d'une table créée avec la première version ───────────── */
IF COL_LENGTH(N'dbo.ref_evenements', N'fichier_banniere') IS NULL
    ALTER TABLE dbo.ref_evenements ADD fichier_banniere nvarchar(100) NULL;
IF COL_LENGTH(N'dbo.ref_evenements', N'fichier_embleme') IS NULL
    ALTER TABLE dbo.ref_evenements ADD fichier_embleme nvarchar(100) NULL;
IF COL_LENGTH(N'dbo.ref_evenements', N'prevision') IS NULL
    ALTER TABLE dbo.ref_evenements ADD prevision bit NULL;
IF COL_LENGTH(N'dbo.ref_evenements', N'type_prevision') IS NULL
    ALTER TABLE dbo.ref_evenements ADD type_prevision nvarchar(30) NULL;
IF COL_LENGTH(N'dbo.ref_evenements', N'analogue') IS NULL
    ALTER TABLE dbo.ref_evenements ADD analogue nvarchar(30) NULL;
IF COL_LENGTH(N'dbo.ref_evenements', N'coefficient_validations') IS NULL
    ALTER TABLE dbo.ref_evenements ADD coefficient_validations decimal(4, 2) NULL;
IF COL_LENGTH(N'dbo.ref_evenements', N'coefficient_ventes') IS NULL
    ALTER TABLE dbo.ref_evenements ADD coefficient_ventes decimal(4, 2) NULL;
GO

/* ── 3. Contrôles de saisie : refusés par SQL Server dès l'enregistrement ── */
-- Fin de service jusqu'à 06h le lendemain (30) : une soirée, un concert ou une fête peut durer toute la nuit, jusqu'aux
-- premiers trains. Une règle plus ancienne (minuit au plus, 24 ; ou 04h, 28) est remplacée.
IF EXISTS (SELECT 1 FROM sys.check_constraints
           WHERE name = N'ck_ref_evenements_heures' AND parent_object_id = OBJECT_ID(N'dbo.ref_evenements')
             AND CHARINDEX(N'<=(30)', definition) = 0)
BEGIN
    ALTER TABLE dbo.ref_evenements DROP CONSTRAINT ck_ref_evenements_heures;
    PRINT N'Fin de service : jusqu''à 06h le lendemain désormais (contrôle ck_ref_evenements_heures remplacé).';
END
IF OBJECT_ID(N'dbo.ck_ref_evenements_heures', N'C') IS NULL
    ALTER TABLE dbo.ref_evenements ADD CONSTRAINT ck_ref_evenements_heures
        CHECK (heure_ouverture BETWEEN 0 AND 23 AND heure_fermeture BETWEEN 1 AND 30
               AND heure_fermeture > heure_ouverture
               OR heure_ouverture IS NULL OR heure_fermeture IS NULL);
IF OBJECT_ID(N'dbo.ck_ref_evenements_coefficients', N'C') IS NULL
    ALTER TABLE dbo.ref_evenements ADD CONSTRAINT ck_ref_evenements_coefficients
        CHECK ((coefficient_validations IS NULL OR coefficient_validations > 0 AND coefficient_validations <= 5)
           AND (coefficient_ventes      IS NULL OR coefficient_ventes      > 0 AND coefficient_ventes      <= 5));
IF OBJECT_ID(N'dbo.ck_ref_evenements_fichiers', N'C') IS NULL
    ALTER TABLE dbo.ref_evenements ADD CONSTRAINT ck_ref_evenements_fichiers   -- un nom de fichier, jamais un chemin
        CHECK ((fichier_banniere IS NULL OR fichier_banniere NOT LIKE N'%[\/:]%' AND fichier_banniere NOT LIKE N'%..%')
           AND (fichier_embleme  IS NULL OR fichier_embleme  NOT LIKE N'%[\/:]%' AND fichier_embleme  NOT LIKE N'%..%'));
-- La prévision ignore les fêtes religieuses d'après le mot « religieux » : une faute de frappe ferait compter
-- leur effet deux fois. Contrôle ajouté seulement si les lignes existantes le respectent déjà.
IF OBJECT_ID(N'dbo.ck_ref_evenements_categorie', N'C') IS NULL
BEGIN
    IF NOT EXISTS (SELECT 1 FROM dbo.ref_evenements WHERE categorie NOT IN ('sport', 'culture', 'religieux', 'autre'))
        ALTER TABLE dbo.ref_evenements ADD CONSTRAINT ck_ref_evenements_categorie
            CHECK (categorie IN ('sport', 'culture', 'religieux', 'autre'));
    ELSE
        PRINT N'⚠ Catégories hors de la liste sport, culture, religieux, autre : corrigez-les, puis relancez ce script.';
END
GO

/* ── 4. date_maj se met à jour seule à chaque modification ──────────────────
   Le job quotidien du pipeline s'en sert : un événement ajouté, modifié ou
   désactivé est pris en compte par la prévision dès le lendemain matin.    */
CREATE OR ALTER TRIGGER dbo.trg_ref_evenements_date_maj
ON dbo.ref_evenements
AFTER UPDATE
AS
BEGIN
    SET NOCOUNT ON;
    IF TRIGGER_NESTLEVEL(@@PROCID) > 1 RETURN;
    UPDATE e
    SET date_maj = SYSDATETIME()
    FROM dbo.ref_evenements AS e
    JOIN inserted AS i ON i.code_evenement = e.code_evenement;
END
GO

/* ── 4 bis. Journal des modifications ───────────────────────────────────────
   Chaque ajout, modification, masquage ou suppression est noté, quel que soit
   l'outil (page d'admin ou SSMS) : quand, qui, et ce qui a changé.
   Qui : le compte de la page d'admin, sinon le compte SQL (SSMS).
   La page « Journal des modifications » de la page d'admin le lit.         */
IF OBJECT_ID(N'dbo.ref_evenements_journal', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.ref_evenements_journal (
        id              int IDENTITY(1, 1) NOT NULL CONSTRAINT pk_ref_evenements_journal PRIMARY KEY,
        date_action     datetime2(0)   NOT NULL CONSTRAINT df_ref_evenements_journal_date DEFAULT (SYSDATETIME()),
        action          varchar(12)    NOT NULL,   -- ajout, modification, masquage, reactivation, suppression
        code_evenement  varchar(30)    NOT NULL,
        libelle         nvarchar(80)   NULL,
        changements     nvarchar(2000) NULL,       -- « début : 20/02/2027 → 21/02/2027 ; … »
        auteur          nvarchar(128)  NOT NULL,
        outil           nvarchar(128)  NULL        -- application qui a écrit : page d'admin, SSMS…
    );
    CREATE INDEX ix_ref_evenements_journal_code ON dbo.ref_evenements_journal (code_evenement, date_action);
    PRINT N'Table dbo.ref_evenements_journal créée.';
END
GO

CREATE OR ALTER TRIGGER dbo.trg_ref_evenements_journal
ON dbo.ref_evenements
AFTER INSERT, UPDATE, DELETE
AS
BEGIN
    SET NOCOUNT ON;
    -- Déclenché par la mise à jour de date_maj (autre déclencheur) : rien de nouveau à noter.
    IF TRIGGER_NESTLEVEL() > 1 RETURN;
    DECLARE @auteur nvarchar(128) = COALESCE(CAST(SESSION_CONTEXT(N'auteur') AS nvarchar(128)), ORIGINAL_LOGIN());
    INSERT INTO dbo.ref_evenements_journal (action, code_evenement, libelle, changements, auteur, outil)
    SELECT a.action, COALESCE(i.code_evenement, d.code_evenement), COALESCE(i.libelle, d.libelle),
           LEFT(c.changements, 2000), @auteur, APP_NAME()
    FROM inserted AS i
    FULL OUTER JOIN deleted AS d ON d.code_evenement = i.code_evenement
    CROSS APPLY (SELECT action = CASE
        WHEN d.code_evenement IS NULL THEN 'ajout'
        WHEN i.code_evenement IS NULL THEN 'suppression'
        WHEN i.actif = 0 AND d.actif = 1 THEN 'masquage'
        WHEN i.actif = 1 AND d.actif = 0 THEN 'reactivation'
        ELSE 'modification' END) AS a
    CROSS APPLY (SELECT changements = CASE
        WHEN d.code_evenement IS NULL THEN CONCAT(N'du ', CONVERT(nvarchar(10), i.date_debut, 103), N' au ',
             CONVERT(nvarchar(10), i.date_fin, 103), N' ; ', i.categorie, N' ; gares : ',
             COALESCE(NULLIF(i.gares_concernees, N''), N'tout le réseau'))
        WHEN i.code_evenement IS NULL THEN NULL
        ELSE STUFF(CONCAT(
          CASE WHEN EXISTS (SELECT i.libelle EXCEPT SELECT d.libelle)
               THEN CONCAT(N' ; nom : ', d.libelle, N' → ', i.libelle) END,
          CASE WHEN EXISTS (SELECT i.libelle_court EXCEPT SELECT d.libelle_court)
               THEN CONCAT(N' ; nom court : ', COALESCE(d.libelle_court, N'(vide)'), N' → ', COALESCE(i.libelle_court, N'(vide)')) END,
          CASE WHEN EXISTS (SELECT i.categorie EXCEPT SELECT d.categorie)
               THEN CONCAT(N' ; catégorie : ', d.categorie, N' → ', i.categorie) END,
          CASE WHEN EXISTS (SELECT i.date_debut EXCEPT SELECT d.date_debut)
               THEN CONCAT(N' ; début : ', CONVERT(nvarchar(10), d.date_debut, 103), N' → ', CONVERT(nvarchar(10), i.date_debut, 103)) END,
          CASE WHEN EXISTS (SELECT i.date_fin EXCEPT SELECT d.date_fin)
               THEN CONCAT(N' ; fin : ', CONVERT(nvarchar(10), d.date_fin, 103), N' → ', CONVERT(nvarchar(10), i.date_fin, 103)) END,
          CASE WHEN EXISTS (SELECT i.gares_concernees EXCEPT SELECT d.gares_concernees)
               THEN CONCAT(N' ; gares : ', COALESCE(NULLIF(d.gares_concernees, N''), N'tout le réseau'), N' → ',
                           COALESCE(NULLIF(i.gares_concernees, N''), N'tout le réseau')) END,
          CASE WHEN EXISTS (SELECT i.heure_ouverture, i.heure_fermeture EXCEPT SELECT d.heure_ouverture, d.heure_fermeture)
               THEN CONCAT(N' ; horaires : ',
                           CASE WHEN d.heure_ouverture IS NULL OR d.heure_fermeture IS NULL THEN N'habituels'
                                ELSE CONCAT(d.heure_ouverture, N'h-', d.heure_fermeture, N'h') END, N' → ',
                           CASE WHEN i.heure_ouverture IS NULL OR i.heure_fermeture IS NULL THEN N'habituels'
                                ELSE CONCAT(i.heure_ouverture, N'h-', i.heure_fermeture, N'h') END) END,
          CASE WHEN EXISTS (SELECT i.objectif_voyageurs EXCEPT SELECT d.objectif_voyageurs)
               THEN CONCAT(N' ; objectif : ', COALESCE(CONVERT(nvarchar(12), d.objectif_voyageurs), N'(vide)'), N' → ',
                           COALESCE(CONVERT(nvarchar(12), i.objectif_voyageurs), N'(vide)')) END,
          CASE WHEN EXISTS (SELECT i.fichier_banniere EXCEPT SELECT d.fichier_banniere)
               THEN CONCAT(N' ; bannière : ', COALESCE(d.fichier_banniere, N'(aucune)'), N' → ', COALESCE(i.fichier_banniere, N'(aucune)')) END,
          CASE WHEN EXISTS (SELECT i.fichier_embleme EXCEPT SELECT d.fichier_embleme)
               THEN CONCAT(N' ; emblème : ', COALESCE(d.fichier_embleme, N'(aucun)'), N' → ', COALESCE(i.fichier_embleme, N'(aucun)')) END,
          CASE WHEN EXISTS (SELECT i.prevision EXCEPT SELECT d.prevision)
               THEN CONCAT(N' ; prise en compte : ', CASE d.prevision WHEN 1 THEN N'oui' WHEN 0 THEN N'non' ELSE N'auto' END,
                           N' → ', CASE i.prevision WHEN 1 THEN N'oui' WHEN 0 THEN N'non' ELSE N'auto' END) END,
          CASE WHEN EXISTS (SELECT i.type_prevision EXCEPT SELECT d.type_prevision)
               THEN CONCAT(N' ; famille : ', COALESCE(d.type_prevision, N'(catégorie)'), N' → ', COALESCE(i.type_prevision, N'(catégorie)')) END,
          CASE WHEN EXISTS (SELECT i.analogue EXCEPT SELECT d.analogue)
               THEN CONCAT(N' ; analogue : ', COALESCE(d.analogue, N'(vide)'), N' → ', COALESCE(i.analogue, N'(vide)')) END,
          CASE WHEN EXISTS (SELECT i.coefficient_validations EXCEPT SELECT d.coefficient_validations)
               THEN CONCAT(N' ; effet validations : ', COALESCE(CONVERT(nvarchar(8), d.coefficient_validations), N'mesuré'), N' → ',
                           COALESCE(CONVERT(nvarchar(8), i.coefficient_validations), N'mesuré')) END,
          CASE WHEN EXISTS (SELECT i.coefficient_ventes EXCEPT SELECT d.coefficient_ventes)
               THEN CONCAT(N' ; effet ventes : ', COALESCE(CONVERT(nvarchar(8), d.coefficient_ventes), N'mesuré'), N' → ',
                           COALESCE(CONVERT(nvarchar(8), i.coefficient_ventes), N'mesuré')) END
        ), 1, 3, N'') END) AS c
    WHERE a.action <> 'modification' OR c.changements IS NOT NULL;
END
GO

/* ── 5. Droits de lecture ─────────────────────────────────────────────────── */
IF DATABASE_PRINCIPAL_ID(N'tdb_lecture') IS NOT NULL
    GRANT SELECT ON dbo.ref_evenements TO tdb_lecture;          -- tableau de bord (lecture seule)
ELSE
    PRINT N'⚠ Compte tdb_lecture absent : le créer avec securite/compte_lecture_seule.sql, puis relancer ce script.';
-- Pipeline de prévision, s'il n'utilise pas un compte qui a déjà ce droit :
-- GRANT SELECT ON dbo.ref_evenements TO [compte_du_pipeline];  -- A ADAPTER
GO

/* ── 5 bis. Compte de la page d'admin : tdb_evenements ───────────────────────
   Lire, ajouter et modifier les événements ; jamais supprimer (la page masque,
   elle n'efface pas). L'administrateur crée le compte une fois sur le serveur
   (bloc commenté ci-dessous) ; ce script l'ajoute à la base s'il n'y est pas
   encore, puis lui donne ses droits. Créé après un premier passage du script :
   relancer le script.                                                        */
IF DATABASE_PRINCIPAL_ID(N'tdb_evenements') IS NULL AND SUSER_SID(N'tdb_evenements') IS NOT NULL
BEGIN
    CREATE USER tdb_evenements FOR LOGIN tdb_evenements;
    PRINT N'Compte tdb_evenements ajouté à la base ' + DB_NAME() + N'.';
END
GO
IF DATABASE_PRINCIPAL_ID(N'tdb_evenements') IS NOT NULL
BEGIN
    GRANT SELECT, INSERT, UPDATE ON dbo.ref_evenements TO tdb_evenements;
    DENY DELETE ON dbo.ref_evenements TO tdb_evenements;
    GRANT SELECT ON dbo.ref_evenements_journal TO tdb_evenements;   -- page « Journal des modifications »
    IF OBJECT_ID(N'dbo.Ref_Gares') IS NOT NULL
        GRANT SELECT ON dbo.Ref_Gares TO tdb_evenements;            -- liste des gares (sql/3_gares.sql)
    ELSE
        PRINT N'⚠ dbo.Ref_Gares introuvable : donner à tdb_evenements le droit de lire la table de sql/3_gares.sql.';
    PRINT N'Droits du compte tdb_evenements à jour dans la base ' + DB_NAME()
          + N' : lire, ajouter, modifier ; suppression interdite.';
END
ELSE
    PRINT N'Compte tdb_evenements absent du serveur : pour la page d''admin, le créer avec le bloc ci-dessous, puis relancer ce script.';
GO
/* Contrôle : ce que le compte peut VRAIMENT faire. Un refus posé ailleurs (rôle
   db_denydatawriter, refus sur toute la base ou sur le schéma) l'emporte sur
   les droits donnés ci-dessus : le message dit lequel retirer.              */
IF DATABASE_PRINCIPAL_ID(N'tdb_evenements') IS NOT NULL
BEGIN
    DECLARE @lire int, @ajouter int, @modifier int, @supprimer int, @refus nvarchar(max) = N'';
    EXECUTE AS USER = N'tdb_evenements';
    SELECT @lire      = HAS_PERMS_BY_NAME(N'dbo.ref_evenements', N'OBJECT', N'SELECT'),
           @ajouter   = HAS_PERMS_BY_NAME(N'dbo.ref_evenements', N'OBJECT', N'INSERT'),
           @modifier  = HAS_PERMS_BY_NAME(N'dbo.ref_evenements', N'OBJECT', N'UPDATE'),
           @supprimer = HAS_PERMS_BY_NAME(N'dbo.ref_evenements', N'OBJECT', N'DELETE');
    REVERT;
    PRINT N'Droits effectifs de tdb_evenements dans ' + DB_NAME() + N' : lire ' + IIF(@lire = 1, N'oui', N'NON')
          + N', ajouter ' + IIF(@ajouter = 1, N'oui', N'NON') + N', modifier ' + IIF(@modifier = 1, N'oui', N'NON')
          + N', supprimer ' + IIF(@supprimer = 1, N'OUI (à retirer)', N'non') + N'.';
    IF @lire = 0 OR @ajouter = 0 OR @modifier = 0
    BEGIN
        SELECT @refus += NCHAR(10) + N'   - rôle ' + r.name + N' : ALTER ROLE ' + QUOTENAME(r.name)
                         + N' DROP MEMBER tdb_evenements;'
        FROM sys.database_role_members AS m
        JOIN sys.database_principals AS r ON r.principal_id = m.role_principal_id
        WHERE m.member_principal_id = DATABASE_PRINCIPAL_ID(N'tdb_evenements')
          AND r.name IN (N'db_denydatawriter', N'db_denydatareader');
        SELECT @refus += NCHAR(10) + N'   - refus ' + p.permission_name + N' sur '
                         + CASE p.class WHEN 0 THEN N'toute la base : REVOKE ' + p.permission_name + N' FROM tdb_evenements;'
                                        WHEN 3 THEN N'le schéma ' + SCHEMA_NAME(p.major_id) + N' : REVOKE ' + p.permission_name
                                                    + N' ON SCHEMA::' + QUOTENAME(SCHEMA_NAME(p.major_id)) + N' FROM tdb_evenements;'
                                        ELSE OBJECT_SCHEMA_NAME(p.major_id) + N'.' + OBJECT_NAME(p.major_id) END
        FROM sys.database_permissions AS p
        WHERE p.grantee_principal_id = DATABASE_PRINCIPAL_ID(N'tdb_evenements') AND p.state = 'D'
          AND p.permission_name IN (N'SELECT', N'INSERT', N'UPDATE');
        PRINT N'⚠ Un refus posé ailleurs l''emporte sur ces droits. À retirer, puis relancer ce script :'
              + IIF(@refus = N'', NCHAR(10) + N'   - aucun refus sur le compte lui-même : chercher un rôle dont il est membre.', @refus);
    END
END
GO
/* Création du compte de la page d'admin (une fois, par l'administrateur du serveur),
   puis relancer ce script : il ajoute le compte à la base et lui donne ses droits.
USE master;
CREATE LOGIN tdb_evenements WITH PASSWORD = N'<mot de passe long, à mettre dans les secrets du service d''admin>',
       CHECK_POLICY = ON, DEFAULT_DATABASE = <base de la table>;
*/

/* ── 6. Premier événement : les JOJ Dakar 2026 (service de 05h à minuit) ─── */
IF NOT EXISTS (SELECT 1 FROM dbo.ref_evenements WHERE code_evenement = 'JOJ2026')
    INSERT INTO dbo.ref_evenements (code_evenement, libelle, libelle_court, categorie, date_debut, date_fin,
                                    heure_ouverture, heure_fermeture, fichier_banniere, fichier_embleme)
    VALUES ('JOJ2026', N'JOJ Dakar 2026', N'JOJ', 'sport', '2026-10-31', '2026-11-13', 5, 24,
            N'joj2026_banniere.png', N'joj2026_embleme.png');
ELSE
    UPDATE dbo.ref_evenements          -- seulement si les noms manquent : relancer le script ne touche à rien
    SET fichier_banniere = COALESCE(fichier_banniere, N'joj2026_banniere.png'),
        fichier_embleme  = COALESCE(fichier_embleme,  N'joj2026_embleme.png')
    WHERE code_evenement = 'JOJ2026' AND (fichier_banniere IS NULL OR fichier_embleme IS NULL);
GO

/* ── 7. Anciennes colonnes d'images (première version) ─────────────────────
   Supprimées si elles sont vides. Sinon, rien n'est effacé : déposez d'abord
   les images dans assets/evenements/ (les fichiers d'origine), renseignez
   fichier_banniere et fichier_embleme, puis exécutez le bloc 7 bis.        */
IF COL_LENGTH(N'dbo.ref_evenements', N'image_banniere') IS NOT NULL
   AND COL_LENGTH(N'dbo.ref_evenements', N'image_embleme') IS NOT NULL
BEGIN
    DECLARE @avec_image int;
    EXEC sp_executesql
        N'SELECT @n = COUNT(*) FROM dbo.ref_evenements WHERE image_banniere IS NOT NULL OR image_embleme IS NOT NULL',
        N'@n int OUTPUT', @n = @avec_image OUTPUT;
    IF @avec_image = 0
    BEGIN
        EXEC (N'ALTER TABLE dbo.ref_evenements DROP COLUMN image_banniere, image_embleme;');
        PRINT N'Anciennes colonnes d''images supprimées (elles étaient vides).';
    END
    ELSE
        PRINT N'⚠ ' + CAST(@avec_image AS nvarchar(10)) + N' événement(s) ont encore une image dans la base : '
            + N'voir le bloc 7 bis.';
END
GO

/* ── 7 bis. Une fois les fichiers en place : retirer les images de la base ──
ALTER TABLE dbo.ref_evenements DROP COLUMN image_banniere, image_embleme;
*/

/* ── Ajouter un événement sans la page d'admin (exemple) ────────────────────
   1. Déposer l'image dans le dossier des images du serveur ([evenements]
      dossier_images de parametres.toml). La page d'admin le fait seule.
   2. Ajouter la ligne. Sans coefficient, la prévision part de l'effet mesuré
      des événements de la même famille (ici : culture), puis le mesure.

INSERT INTO dbo.ref_evenements (code_evenement, libelle, libelle_court, categorie, date_debut, date_fin,
                                gares_concernees, heure_ouverture, heure_fermeture, fichier_banniere)
VALUES ('FDM2027', N'Festival Diamniadio Musiques', N'Festival', 'culture', '2027-01-13', '2027-01-17',
        N'Diamniadio', 5, 24, N'fdm2027_banniere.png');
*/

/* ── Donner une hypothèse de départ à la prévision (facultatif) ─────────────
UPDATE dbo.ref_evenements
SET coefficient_validations = 1.25, coefficient_ventes = 1.40
WHERE code_evenement = 'FDM2027';
*/

/* ── Afficher un événement sans l'appliquer à la prévision ──────────────────
UPDATE dbo.ref_evenements SET prevision = 0 WHERE code_evenement = 'FDM2027';
*/

/* ── Masquer un événement sans le supprimer (tableau de bord et prévision) ──
UPDATE dbo.ref_evenements SET actif = 0 WHERE code_evenement = 'FDM2027';
*/

/* Vérification */
SELECT code_evenement, libelle, categorie, date_debut, date_fin, heure_ouverture, heure_fermeture,
       fichier_banniere, fichier_embleme, prevision, type_prevision, analogue,
       coefficient_validations, coefficient_ventes, actif, date_maj
FROM dbo.ref_evenements
ORDER BY date_debut;
GO
SET NOEXEC OFF;   -- rétablit l'exécution si le script s'est arrêté sur une base système
GO
