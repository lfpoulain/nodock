# Roadmap

NoDock reste centré sur un besoin : déployer simplement des scripts et de petites apps
Python, Node ou statiques sur un serveur, sans Docker, en sachant toujours ce qui tourne.
L'historique des versions est dans [CHANGELOG.md](CHANGELOG.md).

## Prochaines étapes

- [ ] **Recette sur une VM Debian/Ubuntu vierge**, reboot réel compris
- [ ] **Sonde de disponibilité** optionnelle (HTTP ou TCP), pour distinguer « process
      lancé » et « service qui répond »
- [ ] **Notifications** quand un deploy échoue ou qu'une app plante (webhook sortant)
- [ ] **Deploy automatique** sur push (webhook Git entrant avec jeton), toujours via le
      même plan de deploy
- [ ] **Avant une restauration** : estimation de la taille, de la durée et de l'interruption
- [ ] **Logs** : téléchargement et rotation des logs d'apps

## Pistes à étudier

- **systemd au lieu de PM2** : natif sur Debian, gère les timers (cron), un utilisateur
  par app pour l'isolation et des limites de ressources, et évite Node sur l'hôte pour
  superviser des apps Python.
- **Variables secrètes chiffrées**, avec export et import protégés par mot de passe.
- **Variables partagées dynamiques**, relues à chaque deploy au lieu d'être copiées.
- **Source sans Git** : archive ZIP ou dossier local surveillé.

## Hors périmètre

- Plusieurs serveurs, orchestration, haute disponibilité.
- Reverse proxy et certificats intégrés (NoDock génère les liens, le proxy reste externe).
- Isolation de type conteneur : les apps sont du code de confiance.
