# Veille de prix locale — Pack XP2 Noir Complet

Surveille le prix d'un produit Woodbrass **sans compte, sans e-mail, sans service tiers**.
L'outil lit l'endpoint public Shopify `.js` de la page produit (JSON), enregistre
l'historique, détecte les changements et régénère un rapport HTML autonome.

## Fichiers

| Fichier | Rôle |
|---|---|
| `watch.py` | le veilleur (Python 3.8+, aucune dépendance) |
| `config.json` | URL, libellé, seuil d'alerte, sujet ntfy |
| `history.jsonl` | un relevé par ligne (date, prix, référence, disponibilité) |
| `changes.jsonl` | un événement par changement de prix/référence/disponibilité |
| `report.html` | rapport à ouvrir dans un navigateur (graphique + tableaux) |

## Démarrage

```bash
python3 watch.py            # relève le prix maintenant et met à jour le rapport
open report.html            # (macOS) ; sinon : xdg-open report.html
```

Le premier lancement crée `history.jsonl` avec le prix du moment. Ensuite, l'outil
n'enregistre un relevé que si le prix change, ou une fois par jour (réglable),
ce qui garde l'historique propre.

## Surveillance automatique

L'outil doit tourner sur une machine allumée (PC, Raspberry Pi, NAS…).

**Linux/macOS — cron, toutes les heures :**

```bash
crontab -e
# ajouter :
7 * * * * /usr/bin/python3 /chemin/vers/price-watch/watch.py >> /chemin/vers/price-watch/watch.log 2>&1
```

**Windows — Planificateur de tâches :**
programme `pythonw.exe`, argument `C:\chemin\watch.py`, déclencheur horaire.

**Vérifier que ça tourne :**

```bash
python3 watch.py --report     # régénère le rapport sans relever
```

## Sans machine allumée : GitHub Actions

Le dossier contient `.github/workflows/price.yml` : GitHub exécute le relevé
toutes les heures dans le cloud, sans cron chez toi.

1. Crée un dépôt (public = gratuit et sans limite de minutes) et pousse ce dossier.
2. **Settings → Actions → General → Workflow permissions** :
   choisis « Read and write permissions » (le workflow doit committer l'historique).
3. **Settings → Secrets and variables → Actions** :
   - secret `NTFY_TOPIC` (optionnel, pour les alertes sans e-mail) ;
   - variable `ALERT_BELOW_EUR` (optionnel, ex. `293`).
4. **Settings → Pages** → Deploy from a branch → `main` / `/ (root)`.
   Le rapport sera lisible sur `https://<ton-compte>.github.io/<dépôt>/report.html`.
5. Onglet **Actions** → « Veille de prix » → *Run workflow* pour un premier essai.

Bon à savoir :

- L'historique est versionné : chaque relevé qui change les données crée un commit
  (`history.jsonl`, `changes.jsonl`, `report.html`). Les exécutions sans nouveauté
  ne créent aucun commit : le rapport est déterministe.
- Un commit par jour (relevé de routine) empêche GitHub de désactiver le
  planificateur après 60 jours d'inactivité sur un dépôt public.
- Le planificateur GitHub peut retarder l'exécution de quelques minutes ; sans
  importance pour un prix.
- GitHub envoie un e-mail en cas d'échec par défaut. Tu peux désactiver ces
  notifications dans tes réglages GitHub ; le workflow prévoit aussi une alerte
  ntfy en cas d'échec.
- Dépôt public : l'historique de prix est public (ce sont des prix affichés
  publiquement). Un dépôt privé consomme des minutes Actions (largement dans le
  quota gratuit) mais GitHub Pages privé nécessite un compte payant.

## Réglages (`config.json`)

```json
{
  "url": "https://woodbrass.com/products/<handle>.js",
  "page_url": "https://woodbrass.com/products/<handle>",
  "label": "Nom affiché",
  "daily_snapshot_hours": 24,
  "alert_below_eur": null,
  "ntfy_topic": "",
  "desktop_notify": false
}
```

- `alert_below_eur` : alerte dès que le prix passe sous ce seuil (ex. `293`).
  Laisser `null` pour seulement être alerté à chaque changement.
- `daily_snapshot_hours` : même sans changement, un relevé de routine est
  enregistré à cet intervalle (24 h par défaut).

## Alertes sans e-mail

### Option 1 — ntfy (recommandé, aucun compte)

1. Choisis un sujet long et aléatoire, par ex. `xp2-7f3k9q2m-vr8t`.
2. Mets-le dans `"ntfy_topic"`.
3. Installe l'app **ntfy** (Android, iOS, desktop) et abonne-toi à ce sujet.
4. Test : `curl -d "test" https://ntfy.sh/xp2-7f3k9q2m-vr8t`

Le serveur public ntfy ne demande ni compte ni e-mail. **Le sujet est public** :
toute personne qui le connaît peut lire les messages. N'y mets donc que le nom
du produit et le prix, jamais d'information personnelle. Pour un besoin plus
strict, auto-héberge ntfy ou Gotify.

### Option 2 — notification du bureau (Linux)

`"desktop_notify": true` envoie une notification via `notify-send` à chaque
changement (utile si le PC reste allumé).

### Option 3 — lire le rapport

Le rapport est un fichier HTML local ; tu peux l'ouvrir quand tu veux. Il contient
l'historique, les changements datés et un graphique interactif.

## Ce que l'outil ne peut pas faire

- **Reconstituer le passé** : l'historique commence au premier lancement.
- **Contourner l'anti-bot** : l'endpoint `.js` répond normalement, mais si
  Woodbrass le ferme ou change de plateforme, il faudra adapter l'URL.
- **Garantir un prix** : promos, prix par pays et éco-participation peuvent
  modifier l'affichage ; le rapport conserve le prix de référence pour distinguer
  une vraie baisse d'un changement de prix barré.

## Vérifier l'intégrité des données

```bash
python3 -c "import json;[json.loads(l) for l in open('history.jsonl')];print('ok')"
```

## Suivre un autre produit

Remplace `url` par l'endpoint `.js` du produit et `page_url` par l'URL affichée.
L'endpoint `.js` s'obtient en ajoutant `.js` à l'URL produit, par exemple :

```
https://woodbrass.com/products/woodbrass-xp2-noir-354816.js
```

Utilise un dossier séparé (ou renomme `history.jsonl`) pour ne pas mélanger
deux historiques.
