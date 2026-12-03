# Real-time Distributed Logistics & Fleet Tracking

Suivi de flotte en quasi temps réel : un **générateur** simule la télémétrie de camions
(Tunisie, routes OSRM réelles), l'écrit dans un **Replica Set MongoDB** (ou un cluster shardé),
et un **dashboard Streamlit** l'affiche. Le dépôt contient aussi les requêtes mesurées
(`queries/`), les scripts de benchmark/panne (`infra/scripts/`) et le rapport (`report/`).

```
generator/  → MongoDB rs0 (mongo1..3)  ← dashboard/ (Streamlit, :8501)
 télémétrie    telemetry · vehicle_state · vehicles      queries/ (pipelines partagés)
```

## Prérequis

| Élément | Version |
|---|---|
| Docker + Docker Compose v2 | récent (≥ 15 Go de disque libre, ≈ 4 Go de RAM pour le Replica Set) |
| Python (hors Docker) | 3.11+ |
| Shell pour les scripts `infra/scripts/*.sh` | bash (Git Bash sous Windows) |

## Configuration

```bash
cp .env.example .env     # jamais versionné ; les variables du shell priment sur .env
```

| Variable | Défaut | Rôle |
|---|---|---|
| `MONGO_URI` | `mongodb://localhost:27017/` | Connexion (peut contenir des identifiants : jamais journalisée) |
| `DB_NAME` | `fleet` | Base cible |
| `WRITE_CONCERN` | `majority` | `majority` ou entier (`1` = plus rapide) |
| `MODE` | `realtime` | `realtime` ou `backfill` |
| `TRUCK_COUNT` | `100` | 1 à 999 999 (`vehicle_id` = `VH-` + 6 chiffres) |
| `INTERVAL_SECONDS` / `BATCH_SIZE` / `WORKERS` / `SEED` | `5` / `500` / `1` / `42` | Simulation |
| `DOCS` / `DURATION_SECONDS` | `1000000` / `0` | Backfill : volume ; realtime : durée (0 = continu) |
| `WEATHER` | `on` | Météo Open-Meteo au démarrage (`off` : météo neutre) |
| `LOG_LEVEL` | `INFO` | `DEBUG` … `CRITICAL` |

Une valeur invalide arrête le générateur (code 2) avec la liste de toutes les erreurs.
Dans Docker Compose, l'URI du Replica Set est imposée par `infra/docker-compose.rs.yml` ;
pour la changer (ex. avec authentification), exporter `MONGO_URI_RS` dans le shell.

## Build et déploiement

```bash
# 1. Cluster (3 nœuds), puis initialisation (idempotente)
docker compose -f infra/docker-compose.rs.yml up -d
bash infra/scripts/init-rs.sh && bash infra/scripts/init-db.sh

# 2. Images
docker compose -f infra/docker-compose.rs.yml --profile app build generator dashboard

# 3. Générateur : temps réel continu, ou chargement d'historique
docker compose -f infra/docker-compose.rs.yml --profile app run -d --name fleet-generator generator \
    python -m generator.main --mode realtime --trucks 2000
docker compose -f infra/docker-compose.rs.yml --profile app run --rm generator \
    python -m generator.main --mode backfill --docs 1000000 --trucks 5000 --workers 4

# 4. Dashboard → http://localhost:8501
docker compose -f infra/docker-compose.rs.yml --profile app up -d dashboard
```

`docker stop fleet-generator` déclenche un **arrêt propre** (cycle en cours terminé, résumé
imprimé). Les images tournent sous un utilisateur sans privilèges.

Sans Docker : `pip install -r generator/requirements.txt`, puis `python -m generator.main`
depuis la racine (avec `MONGO_URI` joignable) ; dashboard : `pip install -r dashboard/requirements.txt`
puis `streamlit run dashboard/app.py`.

## Tests

```bash
pip install -r generator/requirements-dev.txt
pytest                      # sans MongoDB ni Internet ; RUN_NETWORK_TESTS=1 pour les appels API réels
```

## Contrats à ne pas casser

- **Format des documents** : `docs/data-model.md`, appliqué par `infra/scripts/init-db.js`.
- **Sortie du générateur** : le bloc `=== Résumé ===` (stdout) est lu par regex par
  `infra/scripts/bench_*.sh` et `shard-experiment.sh`. Les autres messages passent par `logging`.
- **Codes de sortie** : `0` terminé (erreurs d'écriture éventuelles comptées dans le résumé),
  `1` démarrage/écriture impossible, `2` configuration invalide.

## Sécurité — état et limites

- Aucun secret dans le dépôt ; `.env` est ignoré par Git et par Docker.
- Les ports MongoDB et le dashboard ne sont publiés que sur `127.0.0.1`.
- ⚠️ **MongoDB tourne sans authentification** (`--auth` / `--keyFile` non activés) : acceptable
  tant que seul l'hôte local y accède. Avant toute exposition réseau : créer un utilisateur,
  activer `--auth` avec un `--keyFile` partagé entre les nœuds, passer les identifiants via
  `MONGO_URI_RS`, et adapter les `docker exec mongosh` des scripts (`-u`/`-p`). Non fait ici
  car non testable sans cluster.
- Le dashboard n'a pas d'authentification propre : le placer derrière un reverse proxy
  authentifiant s'il doit être exposé.
- Dépendances en intervalles de versions majeures ; pour des builds strictement reproductibles,
  générer un fichier de verrouillage (`pip freeze`) dans votre environnement.

## Limites connues

- Overpass peut être injoignable : les stations-service sont alors **estimées** (une tous les
  45 km, `fuel_source: "estimated"`) ; relancer `python -m generator.build_routes --fuel-only`.
- Open-Meteo peut répondre partiellement : les régions sans réponse ont une météo neutre.
- En backfill, la durée simulée vaut `docs / camions × intervalle` (1 M de docs, 5 000 camions
  ≈ 17 min) : adapter le volume pour que les fenêtres « 24 h » aient du sens.

## Arborescence

| Dossier | Contenu |
|---|---|
| `generator/` | Simulation, producteur MongoDB, itinéraires pré-calculés (`data/routes_osrm.json`) |
| `dashboard/` | Application Streamlit (voir `dashboard/README.md`) |
| `queries/` | Agrégations, mesures `explain`, time series, sharding |
| `infra/` | Docker Compose (Replica Set, cluster shardé), scripts d'init, benchmark, pannes (voir `infra/README.md`) |
| `docs/`, `report/` | Modèle de données ; rapport et données de mesure |
