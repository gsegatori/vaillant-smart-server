# vaillant-smart-server

FastAPI server attorno a [myPyllant](https://github.com/signalkraft/myPyllant). Esposto a OpenHAB per leggere consumo gas, temperature zone, pressione acqua di un sistema Vaillant ibrido (heatpump + boiler) e per impostare modalita'/setpoint.

Caratteristiche chiave per **non farsi rate-limitare da Vaillant**:

- **Cache persistente su disco** (`/data/cache.json`) — sopravvive ai restart, evita di bombardare l'API al boot.
- **TTL diverso per ogni tipo di dato**: gas 4h (cambia mensile), zone 5 min, water pressure 10 min, ecc.
- **Single-flight** per chiave: due richieste concorrenti scatenano una sola chiamata upstream.
- **Serve-stale-on-error**: se l'API Vaillant ti banna o e' giu', gli endpoint ritornano l'ultimo valore noto invece di errore.
- **Pausa sul login fallito**: dopo un login respinto niente nuovi tentativi per 1 min, poi 2, 4, ... fino a 1 h (`LOGIN_BACKOFF_*`); intanto si serve la cache. Prima ogni poll di OpenHAB rifaceva il login (24/min).
- **Pausa per chiave dopo una lettura fallita** (`CACHE_FAILURE_COOLDOWN_S`, max il TTL della chiave): niente nuovi fetch a ogni poll mentre Vaillant e' in errore.
- **Tetti assoluti anti-ban** (`MAX_REQUESTS_PER_HOUR=120`, `MAX_LOGINS_PER_HOUR=4`): valgono anche se le chiamate riescono, agganciati alla sessione HTTP di myPyllant (`app/upstream_guard.py`), quindi coprono ogni percorso di codice. Uso normale: ~5-10 richieste/ora. Contatori in `GET /admin/upstream`.
- **Retry exp-backoff** sui transient (timeout, ClientError, ConnectionError) — default 3 tentativi con `2^attempt` secondi di pausa.
- **Master kill-switch** (`POST /admin/disable` / `POST /admin/enable`): quando disabilitato, gli endpoint servono solo cache (anche scaduta) e **non chiamano Vaillant** — utile per liberare l'API mentre usi l'app ufficiale myVaillant.

## Endpoint

### Compat OpenHAB (URL legacy del progetto v1)

| Verbo | Path | Cache TTL | Output |
|---|---|---|---|
| GET | `/boiler-consumption/{year}/{month}` | 4h | breakdown gas per `DOMESTIC_HOT_WATER`/`HEATING` + totale m³ |
| GET | `/boiler-consumption-current-month` | 4h | uguale al precedente, mese corrente |
| GET | `/zones` | 30min | lista zone (index, nome) |
| GET | `/zone-info/{idx}` | 5min | temp corrente, setpoint, heating state |
| GET | `/zone-flow-temp/{idx}` | 5min | temperatura mandata del circuito |
| GET | `/zone-update/{idx}/{mode}` | — | imposta `manual`/`off`/`time_controlled`, invalida cache |
| GET | `/zone-set-temp/{idx}/{temp}` | — | imposta setpoint, invalida cache |
| GET | `/dhw-set-temp/{idx}/{temp}` | — | set DHW (Domestic Hot Water) temperature, updates/invalidates cache |
| GET | `/apply-preset/{preset}` | — | set preset mode (e.g. `AT_HOME`, `HOLIDAY`, `COMING_BACK`) |
| GET | `/get-water-pressure` | 10min | pressione bar |
| GET | `/get-system-info` | 5min | dump intero system serializzato |
| GET | `/get-system-info-and-data` | 5min | system dump enriched with device data series and daily COP |
| GET | `/get-device-data` | 1h | device energy data and daily COP (`my_energy_data`) |
| GET | `/get-rts` | 10min | real-time statistics (Real Time Statistics) |

### Infra

| Verbo | Path | Cosa fa |
|---|---|---|
| GET  | `/healthz` | liveness probe, no chiamate Vaillant |
| GET  | `/admin/cache` | snapshot stato cache (chiavi, eta', se scaduto) |
| POST | `/admin/enable` | abilita chiamate upstream |
| POST | `/admin/disable` | disabilita upstream, serve solo cache |

## Setup

### Locale (dev)

```bash
cp .env.example .env
# imposta VAILLANT_USER + VAILLANT_PASSWORD nel .env
python3.12 -m venv .venv && .venv/bin/pip install -e ".[test]"
CACHE_FILE=/tmp/vaillant-cache.json BIND_PORT=5001 .venv/bin/python -m app.main
curl http://localhost:5001/zones
```

### Docker (deploy mini PC)

```bash
git clone git@github.com:gsegatori/vaillant-smart-server.git ~/vaillant-smart-server
cd ~/vaillant-smart-server
./update.sh
nano .env  # VAILLANT_USER, VAILLANT_PASSWORD
docker compose restart vaillant-smart-server
```

Aggiornamenti successivi (Plex-style): `cd ~/vaillant-smart-server && ./update.sh`.

⚠ Se modifichi solo `.env` (senza `git pull`), **NON usare** `docker compose restart` — Docker Compose non rilegge il file env su restart. Usa `docker compose up -d --force-recreate` (oppure `./update.sh` che fa già `down + up -d --build`).

## Tuning TTL

Vaillant non documenta i rate limit, ma spammando ti banna per ~ore. I default sono conservativi. Se vuoi cambiarli, edita le variabili `CACHE_TTL_*` nel `.env` (in secondi). Esempio: gas consumption a 24h se il grafico mensile basta aggiornato 1×/giorno → `CACHE_TTL_GAS=86400`.

## Kill-switch dal sitemap OpenHAB

Pattern (come per Rainbird):
1. Crea item `Vaillant_Master_Enabled` (Switch) in OH.
2. Rule che su `received command`:
   - ON → `executeCommandLine ... curl -X POST http://<host>:5000/admin/enable`
   - OFF → idem con `/admin/disable`
3. Sitemap nasconde tutto il resto se `Vaillant_Master_Enabled != ON`.

Cosi' col tap di un bottone "blocca tutto" liberi Vaillant per usare l'app ufficiale.

## Language / Lingua

User messages, operational logs, and the Web Admin UI can be displayed in English or Italian (`en` / `it`):
- **Web Admin UI**: Toggle language instantly with the top-right `[ 🇮🇹 Italiano | 🇬🇧 English ]` buttons. The preference is persisted in browser `localStorage` and synchronized with the backend.
- **Environment**: Set `LANGUAGE=en` or `LANGUAGE=it` in `.env` (or `language: "en"` in `config.yaml`) to set the server-wide default language.
- **Admin API**: `POST /admin/language/{lang}` dynamically switches the active language for user responses and operational server logs at runtime.

## Struttura

```
app/
├── __init__.py
├── config.py         pydantic-settings, lookup .env in piu' posti
├── cache.py          PersistentCache JSON con TTL/serve-stale/single-flight
├── client.py         VaillantClient wrapper myPyllant + retry/backoff
├── messages.py       i18n message catalogs (English and Italian)
└── main.py           FastAPI app + endpoints + middleware access log

tests/                60 test unitari (cache, endpoint con FakeClient, pause e tetti anti-ban, config)
Dockerfile            multi-stage non-root su python:3.12-slim
docker-compose.yml    host network, healthcheck su /healthz
update.sh             deploy/auto-update helper (clone -> pull -> rebuild)
```

## Test

```bash
.venv/bin/pytest                # 60 test verdi
```

Niente test che richiede credenziali Vaillant reali; tutti via `FakeVaillantClient` in `tests/conftest.py`. Lo smoke contro Vaillant reale e' a discrezione (`python -m app.main` + curl).

## Storico v1 (legacy)

La v1 era una Flask app con cache solo in-memory (volatile) e nessun serve-stale. Sostituita da questa v2 con FastAPI + cache persistente + kill-switch. Mantenuti tutti gli URL legacy per non rompere le regole OpenHAB esistenti.
