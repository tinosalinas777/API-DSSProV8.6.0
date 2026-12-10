# dss-collector

Monitoreo de equipos de **DSS Pro** en **Zabbix**, con informes en PDF y Excel.

## Características

- Consulta DSS Pro cada 60 segundos y envía el estado de cada equipo a Zabbix.
- Avisa cambios de nombre, IP o serie, y equipos nuevos o eliminados.
- Genera informes a las 08:00 y 20:00 (Buenos Aires), con envío opcional por Telegram y ntfy.
- Página web para ver el estado y generar y descargar informes.
- Agrupa varios servicios de DSS en un solo servidor lógico.
- Trata las unidades intermitentes apagadas como "apagado por diseño", no como falla.
- Si DSS no responde, no marca los equipos como caídos: informa `dss.collector.up = 0`.

## Arquitectura

```mermaid
flowchart LR
    DSS[DSS Pro] -->|API HTTPS| C[dss-collector]
    C -->|trapper 10051| Z[Zabbix]
    C -->|snapshot.json| R[dss-report]
    Z -->|eventos, API| R
    R --> W[Web :8090]
    R --> N[Telegram / ntfy]
```

| Componente | Función |
|---|---|
| `collector.py` | Recolector (contenedor `dss-collector`) |
| `report.py` | Informes, web y comandos de Telegram (contenedor `dss-report`) |
| `sync_hosts.py` | Herramienta manual para crear y vincular hosts en Zabbix |
| `config/groups.yaml` | Equipos lógicos y unidades intermitentes |
| `config/orgs.yaml` | Respaldo opcional de nombres de organización |
| `zabbix/` | Plantillas y media type de ntfy |
| `reports/` | Informes generados (se conservan 30 días) |

## Requisitos

- Docker con Docker Compose.
- Zabbix accesible en una red Docker existente.
- Usuario de solo lectura en DSS Pro.
- Token de API de Zabbix de solo lectura.

## Instalación

1. Importar en Zabbix (*Data collection > Templates > Import*) `zabbix/template_dss_device.yaml` y `zabbix/template_dss_pro.yaml`.
2. Crear el host `DSS Pro` y asignarle la plantilla *DSS Pro Collector*.
3. Preparar la configuración:
   ```bash
   cp env.example .env
   chmod 600 .env
   nano .env
   ```
4. Dar permiso de escritura en `reports/` al usuario del contenedor:
   ```bash
   mkdir -p reports && sudo chown 10001 reports
   ```
5. Levantar los servicios:
   ```bash
   sudo docker compose up -d --build
   sudo docker logs --tail 20 dss-collector
   ```

La web queda en `http://IP_DEL_SERVIDOR:8090`.

## Variables principales (`.env`)

| Variable | Descripción |
|---|---|
| `ZABBIX_NETWORK` | Red Docker de Zabbix |
| `DSS_URL`, `DSS_USER`, `DSS_PASS` | Acceso a DSS Pro (obligatorias) |
| `DSS_VERIFY_TLS` | Validar el certificado de DSS |
| `ZBX_SERVER`, `ZBX_PORT`, `ZBX_HOST` | Destino de los datos |
| `ZBX_API_URL`, `ZBX_API_TOKEN` | API de Zabbix |
| `INTERVAL` | Segundos entre consultas |
| `REPORT_TIMES`, `REPORT_TZ` | Horarios y zona de los informes |
| `REPORT_KEEP_DAYS` | Días que se conservan los informes |
| `REPORT_WEB_USER`, `REPORT_WEB_PASSWORD` | Acceso a la web |
| `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID` | Envío por Telegram |
| `NTFY_URL`, `NTFY_TOPIC`, `NTFY_TOKEN` | Envío por ntfy |

El resto está comentado en `env.example`.

## Equipos lógicos e intermitentes

En `config/groups.yaml`:

- `groups`: servicios que son un mismo servidor. `channels` puede ser `normal`, `on_demand` o `none`; `status`, `any`, `all` o `ignore`.
- `intermittent`: unidades que se prenden y apagan, definidas por `match_name`, `match_org` o `members`. El colector no envía sus datos a Zabbix; si ya tenían host propio, hay que deshabilitarlo.

Después de editarlo: `sudo docker compose restart dss-collector`.

## Uso

### Comandos de Telegram

| Comando | Acción |
|---|---|
| `/estado` | Resumen en texto |
| `/informe` | PDF y Excel de las últimas 12 h |
| `/informe 24` | Período a elección (1 a 72 h) |
| `/ayuda` | Lista de comandos |

### Informe manual

```bash
sudo docker compose exec dss-report python report.py --now --no-send   # solo genera
sudo docker compose exec dss-report python report.py --now             # genera y envía
```

### Alta de hosts en Zabbix

Requiere un token **de escritura temporal**.

```bash
# Solo muestra el plan
sudo docker compose run --rm -e ZBX_API_TOKEN=TOKEN dss-collector python sync_hosts.py
# Ejecuta
sudo docker compose run --rm -e ZBX_API_TOKEN=TOKEN dss-collector python sync_hosts.py --apply
```

## Operación

```bash
sudo docker ps --format 'table {{.Names}}\t{{.Status}}'
sudo docker logs --tail 20 dss-report
sudo docker compose restart
sudo docker compose up -d --build    # aplicar cambios de código
```

Si el log del colector dice "rechazados por Zabbix", falta importar `template_dss_pro.yaml`.

Para actualizaciones y más detalle, ver [LEEME.md](LEEME.md).

## Seguridad

- No subir `.env` a repositorios ni incluirlo en zips. Conviene excluir también `reports/`.
- La web usa HTTP: solo en la red interna, sin exponer el puerto 8090 a internet.
- Rotar claves y tokens periódicamente.
