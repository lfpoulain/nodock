# Comprendre NoDock en cinq minutes

NoDock lance un script Python, un petit site Node ou un site statique depuis un dépôt
Git, sur un serveur Debian/Ubuntu, **sans Docker**. Chaque app reçoit son runtime
(Python standalone ou Node officiel), son environnement, son port et un process PM2.

Tout l'usage repose sur **quatre états**. L'aperçu de chaque app les réunit dans une carte
**Version**, lue comme une petite frise : en bas la version en ligne (**Déployé**), au-dessus
ce qu'un deploy apporterait (**Prochain deploy**) : les nouveaux commits du **dépôt Git**,
avec leur titre, leur auteur et leur date, et tes réglages enregistrés. L'en-tête dit
« À jour » ou « Mise à jour disponible ». Le **dossier persistant** (`data/`) est affiché à
part : aucun deploy n'y touche.

| État | Ce que c'est | Où c'est stocké |
| --- | --- | --- |
| **Dépôt Git** | Le code publié sur la branche suivie. NoDock vérifie s'il existe un commit plus récent que celui déployé. | Le dépôt distant |
| **Prochain deploy** | Ce que tu prépares : commandes, langage, port, variables. *Enregistrer ne change jamais l'app en marche.* | `apps/<app>/nodock.yml` et `apps/<app>/.env` |
| **Déployé** | Ce qui tourne vraiment : commit, configuration et variables du dernier deploy réussi, statut du process. | `apps/<app>/current/`, `.nodock/deployed-state.json`, configuration PM2 |
| **Dossier persistant** | Ce qui survit aux deploys : le dossier `data/`, avec les fichiers conservés. | `apps/<app>/data/` |

Quand « Prochain deploy » diffère de « Déployé », l'app affiche des
**modifications en attente**. Elles s'appliquent uniquement en cliquant sur **Deployer**.
`Redemarrer` relance la version déployée telle quelle.

## Les parcours

- **Première app** : colle l'URL du dépôt, vérifie « Ce que NoDock va lancer »
  (commande détectée, langage, variables du `.env.example`), clique sur `Continuer`
  puis sur `Lancer le premier deploy`. Si aucun Python ou Node n'est installé, le
  premier deploy installe la version recommandée.
- **Mettre à jour** : pousse sur Git, puis clique sur `Deployer`. Le récap montre le commit
  déployé et le commit cible, les réglages modifiés et les clés de variables modifiées.
  Les valeurs ne sont jamais affichées. Si ces commits modifient le `nodock.yml` du dépôt, le
  récap le signale : ta configuration reste celle qui est déployée, sauf si tu importes.
- **Changer une variable ou une commande** : enregistre (rien ne change en ligne),
  puis `Deployer`, ou directement `Enregistrer et deployer`.
- **Lancer un script sans serveur** (rapport, sauvegarde, import) : dans *Type d'execution*,
  choisis `Une fois` (le script tourne a chaque deploy et a chaque `Redemarrer`) ou
  `Planifie` avec une planification cron (`0 3 * * *` = chaque nuit a 3 h). Un script qui
  se termine proprement affiche `termine` ou `planifie (prochaine execution ...)`, jamais
  `plante`. L'Apercu garde le code de sortie et l'heure du dernier lancement.
- **Garder un fichier** (base SQLite, uploads) : onglet *Fichiers* → `Conserver`. Le
  fichier part dans `data/` et un lien le remplace dans le code. C'est immédiat, l'app
  redémarre quelques secondes. Le fichier peut ne pas encore exister.
- **Effacer les données** : *Configuration* → *Zone danger*, ou la case du récap.
  Une sauvegarde est créée juste avant.

## Ce qui protège tes apps

- **Deploy raté = retour arrière automatique** : l'ancien code, l'ancien process et
  l'ancien état déployé sont restaurés. L'app continue de tourner sur l'ancien commit.
- **Sauvegarde avant chaque deploy**, restaurable depuis l'onglet *Sauvegardes*.
  Avant une restauration, les modifications en attente sont mises de côté dans
  `.nodock/pre-restore/`.
- **Scripts ponctuels et planifies** : un script `Une fois` ou `Planifie` n'est jamais relance
  en boucle. Un premier lancement qui sort avec un code different de 0 fait echouer le deploy
  (et l'ancienne version revient), comme pour un service.
- **Redémarrage du serveur** : les apps qui tournaient sont relancées au démarrage de NoDock.
- **Isolation de l'environnement** : les apps et leurs commandes ne reçoivent jamais
  les variables de NoDock (mot de passe admin, clés, `PYTHONPATH`…).

## Ce que NoDock ne fait pas

- Pas d'isolation forte entre apps (même utilisateur système) : n'héberge que du code
  de confiance.
- Pas de reverse proxy ni de certificats : configure le DNS et le proxy à part.
  NoDock génère les liens.
- Pas de sonde HTTP : « en marche » signifie que le process PM2 est stable, pas que le
  service répond.
