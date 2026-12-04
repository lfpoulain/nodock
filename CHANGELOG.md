# Changelog

Toutes les évolutions notables de NoDock. Les versions suivent [SemVer](https://semver.org/lang/fr/).

## [Non publié]

- **Correction, build avec apps isolées** : le build échouait en `EACCES` sur `.env` (Vite,
  par exemple). Le service `nodock` tournait avec `RestrictSUIDSGID`, qui l'empêchait de
  marquer le nouveau `current/` en setgid, et le `.env` d'exécution restait donc privé à
  NoDock. L'option est retirée du seul service `nodock` quand les apps sont isolées (à
  réinstaller pour en profiter). En plus, si setgid est refusé, les droits du groupe sont
  quand même appliqués, et un fichier écrit dans un dossier du groupe des apps est partagé
  avec lui.
- **Correction, deploy avec apps isolées** : le point de restauration d'avant deploy (et les
  snapshots manuels) échouait en `Permission denied` dès qu'une app créait des fichiers
  privés (`0600`) dans `data/` ou `current/` : NoDock, qui n'est que dans le groupe des apps,
  ne pouvait plus les lire. Avant l'archive, le runner rend ces fichiers lisibles par le
  groupe (sans suivre les liens). Ce groupe ne contient que l'utilisateur des apps et NoDock.
- **Sécurité, API admin de Caddy** : en mode publication, l'installateur la déplace de
  `127.0.0.1:2019` vers un socket Unix que seul l'utilisateur `caddy` peut ouvrir. Avant, une
  app (ou tout process local) pouvait réécrire la configuration de Caddy, par exemple retirer
  la restriction `NODOCK_ALLOWED_IPS` du dashboard. `NODOCK_CADDY_ADMIN_SOCKET=0` garde
  l'ancien comportement ; une directive `admin` déjà présente est conservée.
- **Sécurité, apps derrière Caddy** : avec la publication active, les commandes de démarrage
  proposées par NoDock (uvicorn, gunicorn, Flask, Vite, site statique) écoutent sur
  `127.0.0.1` au lieu de `0.0.0.0`. Le port d'une app reste fermé même si le pare-feu est
  coupé. Sans publication (accès direct sur le réseau local), rien ne change.
  `NODOCK_APPS_HOST` force une autre adresse. Les commandes déjà enregistrées ne changent pas,
  sauf `--host` d'uvicorn, déjà réécrit à chaque deploy.

## [1.8.0] — 2026-12-03

- **Apps isolées de NoDock** : les apps, PM2 et toutes les commandes qui exécutent leur code
  (installation, build, migrations, `pip freeze`, outils) tournent avec l'utilisateur
  `nodock-apps`, via le nouveau service `nodock-runner`. Une app ne peut plus lire la base,
  la clé de session, la double authentification, la clé GitHub, les variables partagées ni
  `nodock.env`, donc plus prendre la main sur NoDock. Si le runner est arrêté, rien ne se
  lance à la place avec l'utilisateur de NoDock. `NODOCK_SEPARATE_APPS=0` garde l'ancien
  fonctionnement ; les apps d'une installation existante sont relancées avec le nouvel
  utilisateur à la mise à jour.
- NoDock ne lance plus Git ni de binaire dans les dossiers où les apps écrivent : les
  checkouts de deploy sont dans `data/deploy-plans/`, la version du venv vient de
  `pyvenv.cfg`. Les fichiers d'app sont lus sans suivre un lien qui sort du dossier de l'app.
- La page Paramètres indique si l'isolation des apps est active.

## [1.7.1] — 2026-12-03

- **Correction, versions Node** : la recherche échouait entièrement depuis que nodejs.org
  publie des pré-versions (Node 27 alpha) ; elles sont maintenant ignorées. Le premier deploy
  d'une app Node sur un serveur sans Node (installation de la version recommandée) était
  aussi touché.
- **Python et Node** : après **Rechercher**, les versions disponibles s'affichent dans une
  vraie liste déroulante (la liste de suggestions ne s'ouvrait qu'en tapant, selon le
  navigateur).

## [1.7.0] — 2026-12-03

- **Dépôts privés GitHub** : Paramètres → GitHub → **Connecter GitHub** crée une app GitHub
  privée sur ton compte (ou une organisation) ; tu choisis les dépôts, NoDock les lit en
  lecture seule avec des jetons d'une heure. Les URL `https://` et `git@github.com:`
  fonctionnent pour la détection, le récap, les mises à jour et les deploys. **Nouvelle app**
  propose la liste de tes dépôts.
- Les jetons ne passent jamais par une URL, une ligne de commande ou un log ; les jetons
  GitHub sont masqués dans les journaux.
- L'installateur ajoute `openssl` (signature des demandes de jeton).
- **Installateur, pare-feu** : une règle SSH déjà présente dans ufw (par exemple limitée à
  l'IP de l'admin) est gardée telle quelle. Avant, le mode VPS ajoutait `allow 22/tcp` par-dessus
  et rouvrait SSH à tout Internet.

## [1.6.0] — 2026-12-03

Prêt pour un VPS, géré à distance, avec des apps publiées en HTTPS.

- **Onglet Publication** : une app passe en ligne sur son nom de domaine en HTTPS (Caddy,
  Let's Encrypt), avec vérification DNS avant de publier, état du certificat, liste d'IP
  autorisées et mot de passe facultatifs, journal des visites et page « indisponible » quand
  l'app est arrêtée. La publication suit les deploys et disparaît avec l'app. Vue d'ensemble
  dans Paramètres.
- La configuration de Caddy est écrite par une unité root (`nodock-proxy`) qui revalide la
  liste préparée par NoDock : NoDock et ses apps n'ont aucun droit sur Caddy.
- `NODOCK_PROXY=1` : publier les apps en gardant NoDock privé (VPN). Caddy vient de son dépôt
  officiel (2.8 ou plus récent).
- **Mode VPS dans l'installateur** : `NODOCK_DOMAIN=nodock.example.com` fait écouter NoDock
  sur `127.0.0.1`, installe Caddy (HTTPS Let's Encrypt), active les cookies `Secure` et un
  pare-feu ufw (SSH, 80, 443). `NODOCK_ALLOWED_IPS` restreint l'accès à des IP.
- **Double authentification (TOTP)** dans Paramètres, compatible avec toute application
  d'authentification ; chaque code ne sert qu'une fois. L'activer déconnecte les autres
  sessions.
- **Commandes de secours** sur le serveur : `nodock disable-2fa` et `nodock reset-password`.
- **En-têtes de sécurité** : Content-Security-Policy sans script inline, anti-framing,
  `nosniff`, HSTS en HTTPS, pages non mises en cache. `/docs` et `/openapi.json` ne sont plus
  publiés.
- **Bac à sable systemd** pour `nodock` et `nodock-pm2` (`NoNewPrivileges`,
  `ProtectSystem=full`, `PrivateTmp`, aucune capability) ; `NODOCK_HARDEN=0` le retire.
- Derrière un reverse proxy local, la limite de connexions compte la vraie adresse du client
  (`NODOCK_TRUSTED_PROXIES`).
- Ménage : code mort retiré (`env_refs` et des fonctions plus appelées), modèles d'issue et
  de pull request, `shellcheck` dans l'intégration continue.

## [1.5.0] — 2026-10-26

- **nodock.yml du dépôt modifié** : quand les nouveaux commits changent le `nodock.yml` du
  dépôt, la carte Version de l'aperçu l'indique (« à vérifier »), et le récap liste les
  réglages concernés (commande de démarrage, fichiers conservés, port…) avec **Comparer et
  importer**. Un deploy garde toujours ta configuration ; pas d'alerte quand le fichier n'a
  pas changé depuis le commit déployé.
- L'installateur repart d'un dossier `build/` vide : un fichier supprimé du dépôt ne reste
  plus dans le paquet installé.

## [1.4.0] — 2026-10-26

Prêt pour un dépôt public.

- **Licence MIT**, `SECURITY.md` (modèle de menace et signalement privé d'une faille) et
  `CONTRIBUTING.md`.
- **Mot de passe initial généré** : sans `NODOCK_ADMIN_PASSWORD`, l'installateur crée un mot
  de passe aléatoire et l'affiche à la fin, au lieu de `admin` / `admin`.
- **Connexions limitées** : après 5 échecs en 15 minutes, une adresse doit attendre, même
  avec le bon mot de passe.
- README avec captures d'écran et présentation en anglais.
- Tableau de bord : le langage et sa version passent sous le nom de l'app (une colonne de
  moins), la date du deploy tient sur une ligne.
- Le badge du bouton Deployer compte aussi un nouveau commit déjà vu, sur tous les onglets.
- Correction : un site statique sans commande de démarrage n'apparaît plus « modifié » juste
  après son deploy.

## [1.3.0] — 2026-10-26

- **Carte Version** dans l'aperçu, à la place des panneaux « Déployé » et « Prochain deploy » :
  une petite frise avec la version en ligne en bas et, au-dessus, ce qu'une mise à jour
  apporterait. On y voit les nouveaux commits du dépôt (titre, auteur, date) et les réglages
  enregistrés. L'en-tête dit « À jour » ou « Mise à jour disponible », avec un seul bouton
  « Voir et déployer ».
- Le récap de deploy reprend la même frise pour le code, et son tableau de configuration
  compare « Actuellement » et « Après ce deploy ».
- Nouvelle API `GET /api/v1/apps/<app>/updates` : l'état Git plus les nouveaux commits, lus
  dans un clone temporaire, sans toucher à l'app.

## [1.2.1] — 2026-10-23

- Aperçu plus compact quand rien n'attend : Déployé, Prochain deploy et le dossier persistant
  tiennent sur trois lignes d'une seule carte. Les deux grands panneaux reviennent dès qu'une
  modification attend ou pour le premier deploy ; un nouveau commit détecté sur le dépôt fait
  apparaître « Voir le récap ».

## [1.2.0] — 2026-10-22

Nouvelle interface, plus lisible et moins austère.

- **Aperçu en deux questions** : **Déployé** (ce qui tourne en ce moment) à côté de
  **Prochain deploy** (ce que le bouton Deployer va appliquer : nouveau commit du dépôt Git,
  configuration, variables, ligne par ligne). Le dossier `data/`, renommé **Dossier
  persistant** (ex « Données conservées »), est affiché à part. Le panneau qui demande une
  action (modifications en attente, app plantée) est coloré.
- **Configuration rangée par moment d'application** : menu latéral, une carte par section
  (Dépôt Git, Lancement, Exécution et port, Options avancées, Outils), puis « Tout de suite »
  (nom et adresse, fichiers conservés) et « Autres ». La barre d'enregistrement reste visible
  et signale les modifications non enregistrées.
- **Fichiers** : le premier dossier s'appelle « Dossier de l'app (`current/`) » et chaque
  fichier porte une étiquette, `depot` (remplacé à chaque deploy, modification temporaire),
  `conserve` (lien vers `data/`, modification permanente) ou `genere par NoDock` (`.env`).
  Le bandeau qui disait que toute modification y était temporaire, faux pour les fichiers
  conservés, est remplacé par cette légende.
- **Tableau de bord** : quatre indicateurs mis à jour en direct (en marche, à vérifier,
  modifications en attente, nouveaux commits). Chaque app a une tuile de langage et une
  bordure à la couleur de son statut.
- **En-tête d'app** teinté selon le langage, statut plus visible, onglets avec icônes.
- **Récap de deploy** : verdict mis en avant, versions déployée et prochaine côte à côte avec
  leur couleur, écarts de configuration surlignés.
- Thème bleu ardoise sobre, sans halos lumineux, bouton principal aux couleurs du logo,
  typographie plus hiérarchisée (fini les petits libellés en majuscules), pastilles de statut
  avec un point, messages avec bordure de couleur.
- Page de connexion refaite. Affichage mobile revu : onglets défilants, indicateurs sur deux
  colonnes.
- Icônes regroupées dans une seule macro, couleurs regroupées dans des variables CSS :
  plus de SVG ni de couleurs dupliqués dans les gabarits.

## [1.1.1] — 2026-10-21

- Les apps déployées par une version antérieure à 1.1 ne sont plus affichées « jamais
  déployé » : au démarrage, NoDock reconstitue leur état déployé à partir de ce qui tourne
  (code de `current/` et son commit, variables du `.env` d'exécution, configuration, date du
  dernier deploy).

## [1.1.0] — 2026-10-21

Refonte de l'usage autour d'un modèle unique, audit complet et stabilisation.

### Nouveau modèle d'usage

- Chaque app affiche quatre états côte à côte : **Dépôt Git**, **Prochain deploy**,
  **Déployé** et **Données conservées** (voir [docs/CONCEPTS.md](docs/CONCEPTS.md)).
- **Modifications en attente** : tout ce qui est enregistré mais pas encore déployé est
  signalé (bandeau, badge sur Deployer, pastille sur les onglets). Enregistrer ne modifie
  jamais l'app en marche ; Redémarrer relance la version déployée.
- **Un seul bouton Deployer** et un **récap** avant chaque deploy : commit déployé et commit
  cible avec la liste des nouveaux commits, écarts de configuration, clés de variables
  modifiées (jamais les valeurs), outils, données conservées, vérifications.
- **Nouvelle app en une page** : on colle l'URL, NoDock montre ce qu'il va lancer (langage,
  commande, port, variables du `.env.example`) avec l'origine de chaque valeur, puis le récap.
  Premier deploy en 3 clics.
- Onglets **Aperçu / Configuration / Variables / Fichiers / Sauvegardes**. L'aperçu contient le
  résultat du dernier deploy, l'historique des deploys et les dernières erreurs d'une app plantée.
- Explorateur de fichiers à deux racines, **Code déployé** (modifications temporaires) et
  **Données conservées** (`data/`). **Conserver** s'applique immédiatement, même pour un
  fichier qui n'existe pas encore (base SQLite).
- **Variables** masquées, avec leur état par rapport au déployé. `.env.example` n'est plus
  qu'une source de suggestions : supprimer une variable la supprime vraiment.
- Libellés français uniques, heures locales, statuts lisibles (en marche, plante, démarrage,
  jamais déployé), affichage mobile vérifié.

### Mode d'exécution des scripts

- `start.mode` : `service` (par défaut), `once` pour un script qui se termine, `cron` avec
  `start.cron` pour un script planifié. Un script qui finit proprement n'est plus pris pour
  un crash. Le mode survit aux restaurations, aux reprises et aux retours arrière.

### Outils aqua

- Carte **Outils** visible dans Configuration : description, version figée, commandes fournies
  et état (installé, au prochain deploy, sera retiré). Boutons Retirer, Version et **Tester**.
- **Ajout guidé** : recherche dans le registre aqua, la dernière version est figée automatiquement.
- **Suggestions d'après le code** (ffmpeg, jq, yq, rclone…) et changements d'outils dans le récap.
- Les binaires du serveur sont marqués « non reproductible », avec **Remplacer par aqua**.

### Fiabilité

- **Retour arrière automatique** quand un deploy échoue : ancien code, venv, processus et état
  déployé restaurés. L'app continue de tourner sur l'ancien commit.
- **Reprise au démarrage d'un deploy interrompu** par un arrêt de NoDock.
- **Relance des apps après un redémarrage** du serveur, selon l'état voulu de chaque app.
  Une app arrêtée volontairement reste arrêtée.
- PM2 tourne dans son propre service (`nodock-pm2`) : redémarrer NoDock n'arrête plus les apps.
- **Installation automatique** du runtime Python ou Node recommandé au premier deploy.
  Téléchargements vérifiés (SHA-256) et installés de façon atomique.
- Un deploy ne réécrit plus la configuration préparée. Le port reste le même d'un deploy à l'autre.
- Projets Python avec `pyproject.toml` seul : dépendances installées, ou erreur claire
  pour uv/Poetry.
- Les commandes de démarrage acceptent la syntaxe shell (`${PORT:-x}`, `&&`, redirections).
- Un `nodock.yml` ou un état déployé corrompu n'empêche plus d'afficher les pages ni de redéployer.
- Un seul lecteur `nodock.yml` (alias, versions lues comme texte, clés inconnues signalées).
- Sauvegardes : copie de côté des modifications en attente avant une restauration, commit
  enregistré dans chaque sauvegarde, anciennes sauvegardes toujours restaurables.

### Sécurité

- Les apps et leurs commandes ne reçoivent plus l'environnement de NoDock : mot de passe admin,
  clés, `PYTHONPATH`…
- URL et branches Git validées et passées après `--`.
- **Changement du mot de passe admin** dans Paramètres. Les sessions ouvertes avec l'ancien
  mot de passe sont invalidées.
- Session expirée : retour à la connexion au lieu d'une erreur brute.

### Corrections notables

- Les jobs restaient bloqués jusqu'à 30 min quand PM2 démarrait son démon.
- Les apps ne revenaient pas après un reboot : la lecture de l'état PM2 bloquait, puis
  arrêtait la reprise.
- Une app en boucle de redémarrage restait affichée « deploying » indéfiniment.
- Conserver un dossier parent pouvait détruire les données d'un chemin enfant.
- Les valeurs `.env` contenant des antislashs étaient altérées.
- Les noms de processus PM2 supplémentaires pouvaient entrer en collision entre apps.
- Les fichiers CSS et JS sont versionnés : pas d'interface périmée en cache après une mise à jour.
- Au total, 90 défauts confirmés par un audit indépendant ont été traités.

### Documentation

- Documentation réécrite : README, concepts, guide d'utilisation, installation,
  développement, référence `nodock.yml`, feuille de route.

### Retiré

- **Analyse IA** du dépôt (et la dépendance `openai`), pour garder NoDock simple.
  Un ancien `config/ai.yml` est ignoré.
- Spécification historique, audit interne et scripts de dev Windows.
- Assistant de deploy en 4 pages, fenêtre « Mettre à jour Git », boutons Redéployer et
  « Sans data », mode expert des variables, page des outils. Les anciennes URL redirigent.
- Code mort et doublons : 109 nettoyages confirmés, parmi lesquels un seul lecteur de
  configuration, des étapes communes au deploy et à la restauration, et l'ancien modèle `Secret`.

### Mise à jour depuis 1.0.x

- Sauvegarder `NODOCK_HOME` et la base, mettre à jour le dépôt, puis relancer
  `scripts/install.sh` avec les mêmes paramètres (voir [docs/INSTALL.md](docs/INSTALL.md)).
- L'installateur crée le service `nodock-pm2` et remplace une fois l'ancien démon PM2 :
  les apps en marche redémarrent une fois.
- La base passe automatiquement à la migration `0002`.
- L'état voulu de chaque app est déduit de son dernier statut connu.

Validation : 577 tests, smoke, e2e PM2 réels (Python, Node, Vite+API, statique), recette
navigateur sur ordinateur et mobile, mise à jour d'une installation existante vérifiée.

## [1.0.1] — 2026-10-12

- Affichage du commit déployé et du commit distant (message, auteur, date) avant une mise à jour Git.
- Aucune reconstruction quand le commit est identique ; commit vérifié figé entre le contrôle et le deploy.
- Révision incluse dans les sauvegardes et restaurée avec le code.

## [1.0.0] — 2026-10-05

Première version livrable, installée en paquet sur serveur.

- Runtimes Node officiels gérés (SHA-256), environnement npm et cache isolés par app.
- Sous-domaine personnalisable par app, avec lien IP:port conservé.
- Plan de deploy lié au commit Git cible, avec vérifications avant création du job.
- Serveur statique protégé (fichiers cachés, `.env`, liens hors du dossier public).
- Sauvegardes couvrant tout `data/`, réservation transactionnelle des ports, verrou partagé
  entre jobs et éditions.
- Migrations Alembic, dépendances verrouillées (`uv.lock`), CI Linux.

## [0.x] — mai à juin 2026

Construction du MVP :

- FastAPI, Jinja, SQLite, connexion admin, CSRF.
- Runtimes Python standalone, venv par app, PM2, logs.
- Création d'app depuis Git, détection du runtime, variables et `.env.example`.
- Configuration locale `nodock.yml`, fichiers et dossiers conservés, explorateur de fichiers.
- Sauvegardes (snapshots) normales et copies complètes du venv, restauration.
- Processus PM2 supplémentaires, outils aqua et binaires système.
- Installateur systemd et premiers tests e2e Python, Node et statiques.
