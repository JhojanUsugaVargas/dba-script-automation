# DBA Script Automation

Automatización en **Python** para ejecutar requerimientos DBA de scripts SQL de forma segura, repetible y auditable, soportando:

1. **Modo Laboratorio Local (`local_lab`)**: pruebas contra una instancia local de SQL Server (ej. `MDGOTINT64335\INSTANCIALOCAL`) con backups nativos `.bak` y simulación de encendido/apagado de Calidad (UAT).
2. **Modo AWS RDS (`aws_rds`)**: encendido automático de RDS si está detenida, túnel opcional vía AWS SSM, backup nativo a S3 (`msdb.dbo.rds_backup_database` + polling de `rds_task_status`), ejecución del script, apagado automático en bloque `finally` y generación de evidencias.
3. **Evidencia y respuesta de correo automática**: genera `audit.json`, `report.html` y un borrador `reply_draft.eml` (`X-Unsent: 1`) listo para abrir en Outlook con doble clic.
4. **GitHub Actions**: validación automática de seguridad SQL en Pull Requests y ejecución controlada con compuerta de aprobación manual (`production-approval`).

---

## Requisitos previos

- Python 3.10+ (probado con Python 3.14 en Windows)
- `SQLCMD.EXE` (ODBC Driver 18 for SQL Server)
- Git
- (Solo para modo AWS RDS) `aws` CLI v2 y credenciales IAM con permisos sobre `rds:DescribeDBInstances`, `rds:StartDBInstance`, `rds:StopDBInstance` y opcionalmente `ssm:StartSession`.

---

## Inicio rápido (Laboratorio Local)

1. Copia `.env.example` a `.env` y ajusta tus credenciales locales (`.env` está ignorado en Git):
   ```powershell
   Copy-Item .env.example .env
   ```

2. Crea y activa el entorno virtual:
   ```powershell
   py -3.14 -m venv .venv
   .\.venv\Scripts\pip.exe install -r requirements.txt
   .\.venv\Scripts\pip.exe install --no-deps -e .
   ```

3. Inicializa las bases de laboratorio (`DbFondos_Lab_PRD` y `DbFondos_Lab_UAT`):
   ```powershell
   .\.venv\Scripts\python.exe -m dba_runner init-lab --config config/environments.yaml --profile local_lab
   ```

4. Valida el script de ejemplo:
   ```powershell
   .\.venv\Scripts\python.exe -m dba_runner validate --request requests/example-MKRS-5750/request.yaml
   ```

5. Ejecuta en modo simulación (`--dry-run`) o ejecución real en laboratorio:
   ```powershell
   # Simulación
   .\.venv\Scripts\python.exe -m dba_runner run --request requests/example-MKRS-5750/request.yaml --config config/environments.yaml --profile local_lab --dry-run

   # Ejecución real en laboratorio local (backups .bak + script + reporte HTML + borrador .eml)
   .\.venv\Scripts\python.exe -m dba_runner run --request requests/example-MKRS-5750/request.yaml --config config/environments.yaml --profile local_lab

   # Programado para las 10:00 PM
   .\.venv\Scripts\python.exe -m dba_runner run --request requests/example-MKRS-5750/request.yaml --config config/environments.yaml --profile local_lab --run-at "22:00"
   ```

6. Revisa los artefactos generados en `runs\<run_id>\`:
   - `report.html`: reporte visual completo.
   - `reply_draft.eml`: doble clic para abrir el borrador en Outlook con tablas y logs listos.
   - `audit.json`: registro técnico estructurado.

---

## Subir a GitHub (`JhojanUsugaVargas`)

1. Crea un repositorio **privado** en GitHub llamado `dba-script-automation`.
2. Conecta el remoto y sube la rama `main`:
   ```powershell
   git remote add origin https://github.com/JhojanUsugaVargas/dba-script-automation.git
   git push -u origin main
   ```

### Configurar aprobación manual y ejecución desde GitHub Actions

1. En GitHub, ve a **Settings → Environments** y crea un entorno llamado `production-approval` con **Required reviewers** (tu usuario o equipo DBA).
2. En **Settings → Secrets and variables → Actions**, agrega los secretos:
   - `LOCAL_SQL_SERVER`, `LOCAL_SQL_USER`, `LOCAL_SQL_PASSWORD`, `LOCAL_BACKUP_DIR`
   - (Para RDS) `AWS_REGION`, `AWS_SQL_USER`, `AWS_SQL_PASSWORD`
3. Para que GitHub ejecute contra tu instancia local o red interna, registra un **Self-Hosted Runner** en **Settings → Actions → Runners → New self-hosted runner**.

---

## Pruebas unitarias

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

---

## Portal Web (DBA Control Center)

Para usar la interfaz gráfica (arrastrar el `.sql`, autocompletar desde el correo, ver ejecución paso a paso en tiempo real y monitorear GitHub Actions):

```powershell
.\.venv\Scripts\python.exe -m dba_runner ui --open
```

Esto abre `http://127.0.0.1:8000` con 4 pestañas:
1. **Cargar Script (.sql)**: pega el correo para extraer los datos automáticamente, arrastra el archivo `.sql`, valida reglas de seguridad y guarda o ejecuta al instante.
2. **Ejecución en Vivo**: muestra cada paso (`Validación` → `Encender RDS` → `Backup` → `Script` → `Detener RDS` → `Evidencias`) y la consola SQL en tiempo real.
3. **GitHub Actions**: dispara `execute-sql.yml` y monitorea en vivo cada job y step (configurando `GITHUB_TOKEN` en `.env`).
4. **Historial y Evidencias**: acceso directo al `report.html` y borrador `reply_draft.eml` de todas las ejecuciones.
