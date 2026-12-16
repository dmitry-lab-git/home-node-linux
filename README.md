# home-node-linux

## Database and Connection (Vault)

The service uses centralized secret storage in the `platform_meta` database (`vault` schema, AES-GCM encryption via `core/db_connection`) along with the local `db.py` helper and `psycopg_pool` connection pools. Local `.env` files are not used for database secrets.

* **Database:** `household`
* **Vault Project / User:** `home-node-linux`
* **Mapping in `routes.py` (`PROJECT_VAULT_PROFILES`):** `household` -> `home-node-linux`, `traffic_tracker` -> `home-node-linux`
* **Required Vault Keys:** `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD`
* **Legacy Fallback (when project is not found in Vault):** `~/Projects/secure_folder/vpn-dmitry-lab/.env.<project>`

### Why Direct `db.py` Calls Worked While `/api/v1/projects/household/ping` Failed with `fe_sendauth: no password supplied`

* Direct calls to `get_cursor("home-node-linux", "household")` in `db.py` queried the `home-node-linux` Vault profile directly, where all connection parameters (`PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD`) were stored.
* Previously, the `/api/v1/projects/{project}/ping` handler in `routes.py` passed the path parameter (`"household"`) directly to `ping_project(project)`. Because `"household"` had no separate Vault entry and `config.py` fell back to an empty password `""`, the connection pool in `db_connection` failed with `fe_sendauth: no password supplied`.
* With `PROJECT_VAULT_PROFILES` configured in `routes.py`, requests to `/api/v1/projects/household/ping` resolve `household` -> `home-node-linux` and pass the `home-node-linux` profile to `ping_project`. Restart the server process after code or connection configuration changes so connection pools are recreated.

### Provisioning Roles, Databases, and Vault Secrets

Use `~/Projects/core/db_connection/provision.sh` (with `.venv` active) to create or update the PostgreSQL role and database and write secrets into Vault:

```bash
cd ~/Projects/home-node-linux
source .venv/bin/activate
PG_HOST=localhost PG_PORT=5432 ~/Projects/core/db_connection/provision.sh

## Mobile Sync Recovery

Цепочка: `ledger-android` -> `HomeNode` -> `home-node-linux` (`:8090`) -> БД `ledger` (`processing.mobile_pre_staging` -> триггер -> `processing.pre_staging_transactions`, `source_type = 'ledger_mobile'`).

| Симптом | Причина | Где чинить |
| --- | --- | --- |
| `timeout` в `HomeNode` | Не запущен `uvicorn`, сменился IP WSL или нет `portproxy` на `8090` | Перезапустить `.bat` с Reflex (он обновляет `portproxy` и фаервол) |
| `Address already in use` на `8090` | Висит старый `uvicorn` | `pkill -f home_node_linux.main:app` и заново запустить `.bat` |
| `500` при приёме батча | Ошибка Vault-профиля `ledger_android`, прав или триггера | Смотреть `/tmp/home-node-linux.log` в WSL |
| `permission denied` в БД | Триггер потерял `SECURITY DEFINER` или нет `SELECT, INSERT` на `mobile_pre_staging` | Накатывать функцию владельцем схемы `processing` в БД `ledger` |
| Поля `ledger_mobile` затёрты | В `receipts_processor` пропал фильтр `source_type != 'ledger_mobile'` | Проверить `GET_NEXT_IMPORTED_PRE_STAGING` в `core/receipts_processor/db_utils/db_queries.py` |

### Быстрая проверка в WSL

```bash
ps aux | grep home_node_linux.main:app | grep -v grep
tail -n 40 /tmp/home-node-linux.log
curl -s http://127.0.0
```

### Аварийный обход без Wi-Fi (USB)

В `cmd` выполнить `adb reverse tcp:8090 tcp:8090` и временно вписать `http://127.0.0.1:8090` в поле URL в `HomeNode`. После возврата на Wi-Fi вернуть `http://<WIN_IP>:8090`.

### Приём снимков баланса (`snapshots`)

- Батч `POST /api/v1/projects/{project}/ledger/batches` принимает опциональный массив `snapshots` из `HomeNode`.
- Снимки пишутся в `processing.mobile_snapshot_pre_staging` (`ON CONFLICT (snapshot_id) DO NOTHING`, `status = 'pending'`) с вычисляемым `balance = balance_minor / 100`.
- Последующая сверка и перенос в `public.acc_balance_snapshot_register` выполняются в БД через `processing.process_all_pending_snapshots()`.

## LLM Agent Context Export

- **WSL Project Path:** `~/Projects/home-node-linux`
- **Downloads Export Command (WSL):**
```bash
OUT="/mnt/c/Users/FUJITSU-U745/Downloads/home_node_linux_context.txt"; PROJ="\$HOME/Projects/home-node-linux"; { find "PROJ" -maxdepth 3 -not -path '*/.venv*' -not -path '*/.*'; find "PROJ" -maxdepth 3 -name "*.py" -not -path '*/.venv*' | sort | while read -r f; do echo -e "\n--- FILE: \${f#PROJ/ ---"; cat "f"; done; } > "\(OUT" && wc -l "\)OUT"
```

## Terminal Output Rule
- **Rule:** Never print large info blocks or file dumps to terminal stdout; always redirect them to a file in `/mnt/c/Users/FUJITSU-U745/Downloads/`.
