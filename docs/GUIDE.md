# Guide d'utilisation

Ce guide suit l'interface de NoDock. Pour le modèle général (Dépôt Git, Prochain deploy,
Déployé, Dossier persistant), lis d'abord [CONCEPTS.md](CONCEPTS.md).

## Créer une app

1. **Nouvelle app**, puis colle l'URL du dépôt. Un chemin local fonctionne aussi pour les
   tests. Le dépôt peut être privé si Git est déjà authentifié sur le serveur (clé SSH ou
   jeton).
2. NoDock lit le dépôt sans le cloner et affiche **Ce que NoDock va lancer** :
   - le nom de l'app ;
   - la branche ;
   - le langage et la commande de démarrage ;
   - le port ;
   - les variables du `.env.example` ;
   - le `nodock.yml` du dépôt, s'il existe.

   Chaque valeur indique sa source : `nodock.yml du depot`, `detecte (fichier)` ou
   `choisi par toi`. **Modifier** permet de la changer.
3. **Options avancées** contient les commandes d'installation, de build et d'avant
   démarrage, le type d'exécution et le sous-domaine.
4. **Continuer** enregistre l'app et ouvre le **récap du deploy**. **Enregistrer sans
   déployer** la garde en brouillon (« jamais déployé »).

Ce que la détection propose :

| Projet | Commande proposée |
| --- | --- |
| Script Python (`main.py`, `app.py`, `bot.py`…) | `python <fichier>`, type `once` si le script n'est ni un serveur ni un bot |
| FastAPI / Starlette | `uvicorn module:app --host 0.0.0.0 --port $PORT` |
| Flask | une commande liée à `0.0.0.0:$PORT` |
| Node avec script `start` | `npm start` (et `npm run build` s'il existe) |
| Site Vite / SPA | build puis service des fichiers sur `$PORT` |
| HTML statique | serveur statique intégré |

## Déployer

Un seul bouton : **Deployer**. Son badge compte les nouveaux commits et les modifications
en attente. Il ouvre le **récap**, qui montre :

- le **code** : la même frise que l'aperçu, les nouveaux commits au-dessus de la version en ligne ;
- la **configuration** : chaque réglage modifié, actuellement → après ce deploy ;
- les **variables** : clés nouvelles, modifiées ou supprimées, **jamais les valeurs** ;
- les **outils** aqua ajoutés, retirés ou changés de version ;
- le **dossier persistant**, avec l'option « Vider le dossier persistant avant le
  deploy » ;
- les **vérifications** : erreurs bloquantes, avertissements, installation automatique d'un
  runtime. Chaque problème a un lien **Corriger** qui ramène ensuite au récap.

Pendant le deploy, la page de la tâche affiche le log en direct. Si le deploy échoue
après le remplacement du code, **la version précédente est restaurée automatiquement**
(code, venv, processus) et l'app continue de tourner. Une sauvegarde est créée avant
chaque deploy.

Pour mettre à jour après un `git push` : **Deployer** depuis la fiche de l'app. La carte
**Dépôt Git** indique « Nouveau commit disponible ».

## Démarrer, arrêter, redémarrer

`Demarrer`, `Arreter` et `Redemarrer` agissent sur la **version déployée**. Ils
n'appliquent jamais les modifications en attente. Une app arrêtée volontairement reste
arrêtée après un reboot du serveur ; une app en marche est relancée automatiquement.

## Scripts ponctuels et planifiés

Par défaut une app est un **service** : PM2 la relance si elle s'arrête. Pour un script
qui se termine (rapport, import, sauvegarde), choisis le **type d'exécution** dans
Configuration (section Exécution et port) :

| Type | Comportement | Statut affiché |
| --- | --- | --- |
| `service` | reste en marche, relancé s'il plante | en marche, plante |
| `once` | lancé à chaque deploy et à chaque Redémarrer | termine (code 0), plante |
| `cron` | comme `once`, plus un lancement à chaque échéance | planifie (prochaine exécution) |

`start.cron` utilise 5 champs (`minute heure jour mois jour-semaine`) à l'heure du serveur,
par exemple `"0 3 * * *"`. `Arreter` suspend aussi la planification.

## Configuration

L'onglet **Configuration** est rangé selon le moment où un réglage s'applique (le menu
de gauche suit les mêmes groupes) :

- **Prochain deploy** : **Dépôt Git** (dépôt et branche), **Lancement** (langage, version,
  commande de démarrage), **Exécution et port**, **Options avancées** (gestionnaire de
  paquets, commandes d'installation, de build et d'avant démarrage, processus
  supplémentaires) et **Outils** (binaires aqua, voir plus bas). Un champ modifié affiche
  `modifie - deploye : <valeur>`. La barre d'enregistrement reste visible en bas de l'écran
  et signale les modifications non enregistrées.
- **Tout de suite** : **Nom et adresse** (nom affiché et sous-domaine) et le lien vers les
  **fichiers conservés**, appliqués sans deploy.
- **Autres** : **nodock.yml du dépôt** (s'il diffère du prochain deploy, **Comparer et
  importer** l'ouvre dans l'éditeur avec un diff) et **Zone danger** (redéployer en
  effaçant les données, supprimer l'app).

**Modifier en YAML** ouvre l'éditeur `nodock.yml`. Il vérifie la syntaxe en direct, signale
les clés ignorées et montre l'écart avec la version déployée.

Un deploy utilise toujours **ta** configuration, jamais le `nodock.yml` du dépôt tel quel :
un push ne change pas en douce le port, la commande ou les fichiers conservés. Quand de
nouveaux commits modifient le `nodock.yml` du dépôt, la carte Version de l'aperçu l'indique,
et le récap liste les réglages concernés avec **Comparer et importer**, pour reprendre ce qui
t'intéresse avant de déployer.

### Plusieurs processus (front + API, worker)

Le process public écoute sur `$PORT`. Les autres sont déclarés explicitement :

```yaml
start:
  command: npm --prefix client run dev -- --host 0.0.0.0 --port $PORT
  processes:
    - name: api
      command: PORT=6174 npm --prefix server run start
```

Pour Vite, la commande publique doit contenir `--host 0.0.0.0 --port $PORT`. Le récap
avertit sinon.

## Variables

L'onglet **Variables** liste les variables du prochain deploy, masquées (`Afficher` pour
les voir), avec leur état face au déployé : nouveau, modifie, supprime, inchange.

- **Modifier les variables** ouvre l'éditeur ligne par ligne. Il accepte aussi un `.env`
  collé.
- **Suggérées par .env.example** liste les clés du dépôt absentes de tes variables. Rien
  n'est ajouté sans clic.
- **Variables fournies par NoDock** : `PORT`, `NODOCK_APP_DATA` et les autres variables
  `NODOCK_*`, ajoutées automatiquement.
- Les **variables partagées** (Paramètres) sont **copiées** dans une app au moment où tu
  les insères ; une modification ultérieure ne se propage pas.

Le fichier est stocké hors du dépôt : `$NODOCK_HOME/apps/<app>/.env`.

## Fichiers et dossier persistant

L'onglet **Fichiers** a deux racines :

- **Dossier de l'app (`current/`)** : le dossier dans lequel tourne l'app. Chaque fichier
  y porte une étiquette :
  - `depot` : un fichier du dépôt Git, remplacé à chaque deploy. Le modifier ici est
    **temporaire** ;
  - `conserve` : un lien vers `data/`, gardé entre les deploys. Le modifier ici est
    **permanent** ;
  - `genere par NoDock` : le `.env`, refait à chaque deploy depuis l'onglet Variables.
- **Dossier persistant (`data/`)** : tout ce qui survit aux deploys, en lecture seule. On y
  trouve les fichiers conservés et ce que l'app écrit dans `NODOCK_APP_DATA`.

**Conserver** un fichier ou un dossier le déplace dans `data/` et le remplace par un lien
dans le code. C'est **immédiat**, l'app redémarre quelques secondes. Le chemin peut ne pas
exister encore, par exemple une base SQLite créée au premier lancement : choisis alors
`fichier` ou `dossier`. **Retirer** recopie le contenu dans le code et garde la copie dans
`data/`.

## Sauvegardes

L'onglet **Sauvegardes** :

- crée une sauvegarde avec le code déployé, la configuration et les variables
  déployées, le dossier persistant et, pour Python, la liste des paquets ;
- **Inclure l'environnement Python complet (venv)** fait une **copie complète** :
  restauration sans réinstallation, archive plus lourde et liée à ce serveur ;
- une sauvegarde automatique précède chaque deploy (rétention configurable), les
  sauvegardes **épinglées** ne sont jamais supprimées automatiquement ;
- **Restaurer** remplace le code, la configuration, les variables et `data/` par ceux de
  la sauvegarde. Tes modifications en attente sont d'abord mises de côté dans
  `.nodock/pre-restore/`.

Une archive contient tes variables et tes données : ne la partage pas.

## Outils (aqua)

La carte **Outils** (Configuration) gère les binaires dont l'app a besoin, installés pour
elle seule par [aqua](https://aquaproj.github.io), sans paquet système :

- **Ajouter** : recherche dans le registre aqua ; la dernière version est **figée**
  automatiquement pour que chaque deploy installe exactement la même chose.
- Chaque ligne indique la description, la version, les commandes fournies et l'état :
  `installe vX`, `au prochain deploy`, `sera retire`.
- **Version** change de version, **Tester** lance `<commande> --version` dans
  l'environnement de l'app.
- **Suggérés d'après le code** : NoDock repère les appels de binaires courants (`ffmpeg`,
  `jq`, `yq`, `rclone`…) et propose le paquet correspondant.
- Un **binaire du serveur (non reproductible)** peut être déclaré en secours
  (`nom=/chemin/absolu`) ; **Remplacer par aqua** apparaît quand l'équivalent existe.

Un token GitHub (`NODOCK_GITHUB_TOKEN`) évite la limite de requêtes de l'API GitHub.

## Versions Python et Node

La page **Python et Node** installe des versions et choisit le défaut de chaque langage.

- Une app en version **Auto** utilise le défaut au prochain deploy.
- Si aucune version n'est installée, le premier deploy installe la version recommandée.
- Une version utilisée par une app ne peut pas être supprimée.
- Les sites statiques sont servis par le Python par défaut.

## Adresses des apps

Dans **Paramètres > Ouverture des apps**, indique un template comme
`https://{subdomain}.example.com` et l'IP du serveur pour les liens directs. Chaque app
choisit son sous-domaine dans **Nom et adresse**. NoDock ne configure ni DNS ni reverse
proxy : il génère les liens **Ouvrir** et **IP:port**.

## Dépôts privés GitHub

**Paramètres → GitHub → Connecter GitHub** :

1. GitHub crée une app privée « NoDock » sur ton compte (ou une organisation dont tu es
   administrateur) : un clic pour confirmer.
2. Tu choisis les dépôts qu'elle peut lire (tous, ou une sélection).
3. De retour dans NoDock, ces dépôts se déploient comme des dépôts publics : colle leur URL
   `https://github.com/...` (ou `git@github.com:...`), ou choisis-les dans la liste de
   **Nouvelle app**.

NoDock n'a qu'un accès en **lecture seule au contenu** des dépôts choisis, avec des jetons
valables une heure. **Choisir les dépôts sur GitHub** change la sélection ;
**Déconnecter** efface la clé de l'app sur le serveur (supprime aussi l'app dans GitHub →
Settings → Developer settings → GitHub Apps).

Le retour depuis GitHub passe par ton navigateur : ça marche aussi sur un réseau local ou
derrière un VPN, sans exposer NoDock.

## Publication sur Internet

Sur un serveur installé en mode VPS (`NODOCK_DOMAIN` ou `NODOCK_PROXY=1`), l'onglet
**Publication** d'une app la met en ligne en HTTPS sur ton nom de domaine :

1. Crée un enregistrement DNS `A` (et `AAAA`) vers le serveur, puis **Vérifier le DNS**.
2. **Publier** : Caddy obtient le certificat en quelques secondes ; l'onglet suit l'état
   (DNS, certificat, application par Caddy).
3. Facultatif : limite l'accès à certaines IP ou demande un mot de passe.

Le bouton **Ouvrir** de l'app mène alors à son adresse HTTPS. **Retirer d'Internet** la
dépublie sans perdre ses réglages ; supprimer l'app la retire aussi de Caddy. Détails et
sécurité : [INSTALL.md](INSTALL.md#publier-les-apps-sur-internet).

## Logs

- **Logs** (fiche de l'app) : `Erreurs (stderr)`, `Sortie (stdout)` ou `Tout`. Une app
  plantée affiche aussi ses dernières erreurs directement dans l'Aperçu.
- **Tâches** : chaque deploy, démarrage, sauvegarde ou installation a son log complet.
- **Journal NoDock** : les logs du serveur NoDock lui-même.

## Compte administrateur

**Paramètres > Compte administrateur** change le mot de passe. Les sessions ouvertes avec
l'ancien mot de passe sont alors fermées. `NODOCK_ADMIN_PASSWORD` ne sert qu'au tout
premier démarrage.

## Dépannage

| Symptôme | Piste |
| --- | --- |
| L'app est `plante` juste après un deploy réussi | Aperçu → « Dernières erreurs de l'app », puis Logs → `Erreurs (stderr)` |
| Un script qui se termine finit `plante` | Choisis le type d'exécution `once` ou `cron` |
| « Version X non installée » | Installe-la dans **Python et Node**, ou repasse la version en Auto |
| L'app n'écoute pas | La commande doit utiliser `$PORT` et `0.0.0.0` |
| Variables vides signalées dans le récap | **Remplir** ouvre l'éditeur, puis retour au récap |
| `ensurepip is not available` (installation) | `sudo apt install -y python3-venv` |
| Port 8080 déjà utilisé | `NODOCK_PORT` dans `/etc/nodock/nodock.env`, puis `sudo systemctl restart nodock` |
