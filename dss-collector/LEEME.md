# dss-collector — monitoreo de DSS Pro en Zabbix + informes

## Qué hace
- **dss-collector**: cada minuto consulta DSS Pro y envía a Zabbix el estado de cada equipo. Los equipos con host
  propio (Asset tag = código DSS) reciben los datos en su host (plantilla "DSS Device"); el resto va al host
  "DSS Pro" (plantilla "DSS Pro Collector"). Avisa cambios de nombre/IP/serie y equipos nuevos o eliminados.
- **dss-report**: informes PDF + Excel a las 08:00 y 20:00 (Buenos Aires), por Telegram/ntfy, y una página web
  (puerto 8090) donde el operador ve el estado, genera y descarga informes.
- **sync_hosts.py**: herramienta manual para crear en Zabbix los hosts que faltan y vincularlos.

## Estructura del proyecto (/opt/dss-collector)
| Archivo | Para qué | ¿Se edita? |
|---|---|---|
| collector.py, report.py, sync_hosts.py | código | solo al actualizar versión |
| Dockerfile, docker-compose.yml, .dockerignore | contenedores | no |
| .env | claves y ajustes REALES (solo en el server, chmod 600) | sí |
| env.example | modelo del .env (sin claves) | no |
| config/groups.yaml | equipos lógicos y unidades intermitentes | sí |
| config/orgs.yaml | respaldo opcional de nombres de organización | rara vez |
| zabbix/template_dss_device.yaml | plantilla de cada equipo (importar en Zabbix) | no |
| zabbix/template_dss_pro.yaml | plantilla del host "DSS Pro" (importar en Zabbix) | no |
| zabbix/mediatype_ntfy.yaml | media type opcional de ntfy | no |
| reports/ | informes generados (se borran a los 30 días) | no |

El estado del colector (encendidos de unidades intermitentes, etc.) vive en el volumen Docker `dss_state`, no en la carpeta.
Backups: no dejar copias .bak dentro de la carpeta; guardarlas en /opt/dss-backups.

## Qué muestra
- **Totales reales**: "Equipos en DSS" es el total que devuelve DSS (sin agrupar servicios ni descartar unidades
  intermitentes), desglosado en Cámara, Domo, NVR, XVR / DVR, NVD y Otro con online y offline de cada uno.
  La clasificación Domo/Otro sale del modelo y nombre; se ajusta con DOME_MODEL_RE y OTHER_MODEL_RE en el .env.
- **Árbol de organizaciones**: el colector lo lee de DSS (GET /admin/API/tree/deviceOrg: códigos, jerarquía y
  nombres, cada 5 min). config/orgs.yaml solo completa nombres si DSS no los entrega.
- **Página web**: totales arriba; en pestañas Offline / Organizaciones / Por tipo / Online; "Generar informe" siempre
  visible. El árbol abre solo las ramas con fallas, despliega los canales de grabadores y decodificadores y tiene
  buscador. Los apagados por diseño van en gris.
- **Informe PDF/Excel**: totales, por tipo, offline (con su organización), resumen por organización y detalle
  "Equipos y canales por organización" (estado ONLINE/OFFLINE/APAGADO y canales). Se personaliza en la web
  (secciones, equipos excluidos, nota) con atajos Completo / Resumido / Solo problemas.
- El detalle "Equipos offline ahora" agrupa los servicios de un mismo servidor (groups.yaml); por eso puede tener
  menos filas que el contador de offline.

## Unidades intermitentes (se apagan y se prenden) — config/groups.yaml, sección `intermittent`
- Apagadas NO son falla: no generan alertas, no cuentan como offline ni bajan el % operativo; se informan como
  "apagado por diseño" y el informe registra cuándo se prenden y apagan.
- Se definen por `match_name` (regex sobre el nombre del equipo), `members` (códigos DSS) o `match_org`
  (nombre o código de organización: incluye todas sus sub-organizaciones). Hoy: UMSAT 1-4 y DOTE / COT.
- Si un `match_org` no coincide con ninguna organización de DSS, el log del colector lo avisa.
- Para estos equipos el colector no manda nada a Zabbix: si ya tenían host propio, eliminarlo o deshabilitarlo
  (el último "offline" quedaría abierto). Los que iban por el host "DSS Pro" se limpian solos al día (lifetime 1d).

## Equipos lógicos (varios servicios de DSS = un servidor) — config/groups.yaml, sección `groups`
- Servidores o PCs que en DSS figuran como varios equipos con la MISMA IP y distintos puertos. Aparecen en Zabbix
  como UN grabador con todos sus canales y un único host con ping.
- channels: normal (cada canal caído alerta) | on_demand (fuentes que transmiten a veces: alertan solo pasado
  {$DSS.STREAM.GRACE.MIN}, 360 min por defecto) | none (ignora canales).
- status: any (por defecto) | all | ignore -> cuándo se considera caído el servidor.
- Después de editar groups.yaml: sudo docker compose restart dss-collector. Host del grupo en Zabbix: sync_hosts.py.

## Zabbix
- Importar (Data collection > Templates > Import) las plantillas de la carpeta zabbix/ cuando cambian.
- Ítems de totales en el host "DSS Pro": dss.stats.total / online / offline / standby y
  dss.stats.<campo>[camera|dome|nvr|xvr|nvd|other]. dss.stats.offline cuenta solo fallas reales.
  Si el log del colector dice "rechazados por Zabbix", falta importar zabbix/template_dss_pro.yaml.
- Anti-falsas-alarmas: los triggers abren problema tras 3 muestras seguidas offline (3 min) y cierran tras 2 online
  (#3 y #2 en las expresiones de las plantillas). En el informe, REPORT_FLAP_MAX_MIN y REPORT_FLAP_MIN_EPISODES
  (.env) definen cuándo varias caídas cortas se agrupan como "intermitencias".

## Operación
- Logs:      sudo docker logs --tail 20 dss-collector   /   sudo docker logs --tail 20 dss-report
- Estado:    sudo docker ps --format 'table {{.Names}}\t{{.Status}}'
- Reiniciar: sudo docker compose restart
- Aplicar cambios de código: sudo docker compose up -d --build
- Informe de prueba (sin enviar): sudo docker compose exec dss-report python report.py --now --no-send
- Informe de prueba (enviando):   sudo docker compose exec dss-report python report.py --now
- Alta/vinculación de hosts (token de ESCRITURA temporal):
    sudo docker compose run --rm -e ZBX_API_TOKEN=TOKEN dss-collector python sync_hosts.py          # solo muestra el plan
    sudo docker compose run --rm -e ZBX_API_TOKEN=TOKEN dss-collector python sync_hosts.py --apply  # ejecuta

## Actualizar a una versión nueva
1. Subir el zip a /tmp del server (scp) y descomprimirlo en /tmp/dss-new.
2. Respaldar: sudo tar czf /opt/dss-backups/dss-collector-$(date +%F-%H%M).tar.gz -C /opt dss-collector
3. Copiar solo el código: sudo cp /tmp/dss-new/{collector.py,report.py,sync_hosts.py,LEEME.md} /opt/dss-collector/
   (NO pisar .env, config/ ni reports/ salvo que se indique)
4. sudo docker compose up -d --build y revisar el log del colector.

## Seguridad
- El .env contiene claves: chmod 600, nunca copiarlo a otros lados ni incluirlo en zips.
- El token de Zabbix del .env debe ser de SOLO LECTURA (rol con host.get y event.get).
- La web usa HTTP con usuario y clave: solo dentro de la red interna; no abrir el puerto 8090 a internet.
- Rotar los tokens y claves periódicamente.
