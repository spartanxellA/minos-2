# minOS 2.0

Monitoreo en tiempo real del riesgo reputacional de personas, empresas, instituciones, áreas de gobierno y países.
Es una reescritura de minOS 1.x (2018), que se hizo con Ionic, Angular, Node.js, Python y MySQL. El backend nuevo
está en Python, igual que los scrapers y el análisis de texto, y el tablero en Next.js.

Documentación:

- [DEPLOY.md](DEPLOY.md): instalar, actualizar y respaldar en un servidor.
- [docs/API.md](docs/API.md): todas las rutas REST, sus parámetros y el canal en vivo.
- [docs/CONFIGURACION.md](docs/CONFIGURACION.md): todas las variables de configuración.

El repositorio principal está en GitLab (`aen-group1/minos-2`) y tiene un espejo en GitHub (`spartanxellA/minos-2`). Un
cambio se fusiona en una sola de las dos plataformas y la otra se sincroniza después; si se fusiona en ambas, cada una
crea su propio commit y los `main` se separan.

## Piezas

| Carpeta | Qué es | Tecnología |
| --- | --- | --- |
| `backend/minos/domain` | Objetivos, menciones, cálculo de riesgo (cuestionario, medios, IRR, alertas) | Python puro |
| `backend/minos/connectors` | Conectores de fuentes (los scrapers): Noticias/RSS (Google Noticias + feeds), X (API v2), YouTube (Data API v3), Bluesky (búsqueda y en vivo por Jetstream), Reddit, páginas propias de Facebook e Instagram, demo | httpx, feedparser, websockets |
| `backend/minos/geo` | Ubicación de las menciones con un nomenclátor local, y el mapa | Python puro |
| `backend/minos/topics` | Nube de temas: palabras, frases y hashtags más mencionados | Python puro |
| `backend/minos/watchlists` | Listas negras: descarga, listas propias, revisión y su API | httpx, rapidfuzz |
| `backend/minos` | API REST y WebSocket del tablero (`/ws/targets/{id}`) | FastAPI, SQLAlchemy 2, PostgreSQL |
| `backend/minos/worker.py` | Proceso aparte con la ingesta (conectores) y el motor de riesgo; escala con varias réplicas | asyncio, Redis |
| `nlp/` | Servicio de análisis: sentimiento para todo, Claude solo para lo negativo, lo dudoso o de alto alcance | FastAPI |
| `web/` | Tablero en vivo en español, inglés y francés | Next.js 16, React 19, ECharts 6 |
| `deploy/` | Caddy (HTTPS) y los scripts de respaldo y restauración | Bash, rclone |
| `data/surveys.json` | Los 2 cuestionarios de minOS 1.6 (107 preguntas, opciones y pesos), migrados tal cual | JSON |

## Cómo fluye una mención

1. Cada conector trae lo nuevo desde su cursor (`connector_cursors`) cuando le toca según su intervalo.
2. `is_relevant` descarta homónimos y términos excluidos; se deduplica por id externo y por huella del texto.
3. El lote se analiza una sola vez (servicio `nlp`, o el mismo diccionario si no responde), se ubica en el mapa (`minos.geo`) y se guarda.
   El diccionario (`nlp/minos_nlp/lexicon.py`) pesa cada palabra y aplica reglas de contexto: negación, intensificadores, "pero", frases hechas, emojis y hashtags. Para agregar palabras basta con editar los diccionarios de ese archivo.
4. La ingesta pide el recálculo por la cola (Redis Stream `minos:recompute`, grupo `risk-engine`: cada pedido lo
   atiende una sola réplica) y avisa de las menciones nuevas.
5. El motor de riesgo recalcula el IRR del objetivo, guarda el punto de la serie y evalúa alertas.
6. Los eventos `mentionsAdded`, `mentionUpdated`, `riskUpdated`, `alertRaised` y `screeningUpdated` salen por Redis pub/sub (`minos:live`); cada instancia
   de la API los reenvía a sus WebSocket.

Con varias réplicas de workers, un candado en Redis por objetivo y fuente evita consultar dos veces lo mismo, y otro
evita que dos réplicas hagan el recálculo completo periódico a la vez.

Modos (`MINOS_ROLE`):

- `all` (por omisión): la API corre también la ingesta y el motor de riesgo. Sin `MINOS_REDIS_URL` todo va en memoria
  dentro de un proceso; sirve para desarrollo y pruebas.
- `api`: la API solo sirve datos y WebSocket. Los workers corren con `python -m minos.worker`, que exige
  `MINOS_REDIS_URL`.

## Fuentes

Cada conector se apaga solo si le falta su llave (variables en `.env.example`).

| Fuente | Qué trae | Necesita |
| --- | --- | --- |
| Noticias | Google Noticias por nombre y los feeds RSS de medios en `RSS_FEEDS` (solo las notas que mencionan al objetivo) | nada |
| X | Búsqueda reciente (7 días) de la API v2 | `X_BEARER_TOKEN` (plan de pago de X) |
| YouTube | Videos por nombre | `YOUTUBE_API_KEY` |
| Bluesky | Búsqueda cada 5 min | cuenta con contraseña de aplicación |
| Bluesky en vivo | Todas las publicaciones de la red al momento (Jetstream), filtradas por los objetivos; una sola réplica de workers mantiene la conexión | `BLUESKY_LIVE=true` |
| Reddit | Publicaciones (la API no permite buscar comentarios), en todo Reddit o en los subreddits de `MINOS_CONNECTORS__REDDIT__SUBREDDITS` | app OAuth de Reddit |
| Facebook | Comentarios y publicaciones de visitantes en la página del objetivo, y publicaciones que la etiquetan | `META_ACCESS_TOKEN` y `handles.facebook` = id de la página |
| Instagram | Comentarios en la cuenta del objetivo y publicaciones que la etiquetan | `META_ACCESS_TOKEN` y `handles.instagram` = id de la cuenta profesional |

Facebook e Instagram no permiten buscar menciones públicas: solo se lee lo que pasa en las cuentas propias del
objetivo, con un token de Meta Business que tenga acceso a ellas. Esos comentarios cuentan aunque no nombren al
objetivo. Las cuentas se guardan en `handles` del objetivo: desde el tablero, en "Objetivos" → editar → "Cuenta en…", o
con `PUT /api/targets/{id}`.

**Pausas (RSS, X y YouTube).** Si la fuente responde 401, 402, 403, 404, 410, 429 o 503, el worker la pausa y no la pide en cada ronda:
respeta `Retry-After` o espera un lapso que se duplica con cada fallo (por ejemplo, 429: de 15 min a 6 h; 402: de 6 a
24 h). En RSS se pausa solo el feed (con 429 o 503, todo el sitio); en X y YouTube, la fuente entera. Los feeds de
`RSS_FEEDS` se descargan una vez por ronda para todos los objetivos. YouTube reparte la cuota diaria
(`YOUTUBE_DAILY_QUOTA`) entre los objetivos activos: con muchos, el intervalo se alarga solo.

**Panel "Fuentes".** Muestra si cada fuente tiene llave, cuándo corrió y qué trajo. Un feed en pausa sale como aviso
agrupado, no como error repetido por objetivo. El texto técnico de los errores solo lo ve un administrador.

## Cuentas e inicio de sesión

El tablero, la API y el WebSocket piden iniciar sesión con correo y contraseña. La sesión va en una cookie HttpOnly
(el JavaScript del tablero no la ve), dura 7 días y se puede cerrar desde el tablero. Roles:

| Rol | Puede |
| --- | --- |
| Lector | Ver el tablero, las menciones, las alertas, el mapa, los temas, el análisis, las coincidencias y los cuestionarios contestados |
| Analista | Además, agregar, editar, dar de baja y reactivar objetivos, contestar el cuestionario, corregir el sentimiento de una mención, ubicar menciones anteriores y revisar coincidencias en listas |
| Administrador | Además, borrar objetivos, administrar cuentas (botón "Usuarios"), cargar y borrar listas propias, y ver y exportar la auditoría |

**Inactividad**: si pasan 30 minutos sin que la persona use el tablero (clics, teclas, toques o desplazarse), la
sesión se cierra. Dos minutos antes aparece el aviso "¿Sigues ahí?" con la cuenta regresiva y el botón "Seguir
conectado". Los datos que llegan solos (gráficas en vivo por WebSocket, consultas automáticas) no cuentan como
actividad. La actividad en una pestaña mantiene abiertas las demás del mismo navegador. El servidor también lleva la
cuenta: el tablero le avisa a lo más una vez por minuto (`POST /api/auth/activity`) y, si deja de oírlo (pestaña
cerrada, computadora dormida), rechaza la sesión vencida y cierra los WebSocket abiertos. Cada cierre por inactividad
queda en la auditoría ("Sesión cerrada por inactividad", con `via`: dashboard, server o cleanup). El lapso se cambia
con `IDLE_TIMEOUT_SECONDS` en `.env` (en segundos; `0` lo apaga).

El primer administrador se crea con `ADMIN_EMAIL` y `ADMIN_PASSWORD` en `.env` (solo si todavía no hay cuentas), o
desde la terminal:

```bash
docker compose run --rm migrate python -m minos.users add tu@correo.com --role admin --name "Tu nombre"
docker compose run --rm migrate python -m minos.users password tu@correo.com   # olvidó su contraseña o quedó bloqueada
```

**¿Olvidaste tu contraseña?** En la pantalla de entrada, la persona escribe su correo y le llega un enlace
(`…/#reset=<token>`) para elegir una contraseña nueva. La respuesta es la misma exista o no la cuenta, y el correo se
manda después de responder, así que no revela qué correos tienen cuenta. El enlace sirve una sola vez y vence en una
hora (`MINOS_AUTH__PASSWORD_RESET_TTL`); pedir otro anula el anterior, y cambiar la contraseña por cualquier vía o
desactivar la cuenta anula los pendientes. Al usarlo se cierran todas las sesiones de la cuenta y se quitan sus
bloqueos por intentos. Hay un límite de 3 solicitudes por correo y 10 por IP cada hora. El correo sale por el SMTP de
los avisos (`ALERT_EMAIL_HOST`, `_PORT`, `_USERNAME`, `_PASSWORD` y `_FROM`; `ALERT_EMAIL_TO` no hace falta) con la
dirección de `DASHBOARD_URL`. **Sin SMTP** no sale ningún correo: un administrador abre Usuarios, pulsa "Enlace" en la
cuenta y le hace llegar el enlace que aparece (vale 24 h, `MINOS_AUTH__ADMIN_RESET_LINK_TTL`). Todo queda en
Auditoría: solicitudes (con el motivo si no se mandó: cuenta inexistente, desactivada, límite o sin SMTP), correos que
fallaron, enlaces generados y contraseñas restablecidas; nunca el token.

Seguridad: contraseñas con scrypt y mínimo 10 caracteres. Contra fuerza bruta, con contadores en Redis que valen igual
para correos con y sin cuenta (un bloqueo no revela qué correos existen) y que responden `429` con `Retry-After`:
5 fallos con un correo desde una IP bloquean ese correo en esa IP 15 minutos (la persona dueña sigue entrando desde la
suya); 30 fallos con un correo desde varias IP en una hora lo bloquean para todos; 20 fallos desde una IP con cualquier
correo en 15 minutos bloquean esa IP. Los bloqueos de correo y de IP quedan en Auditoría y avisan por los canales de
notificaciones (máximo 6 avisos por hora). Se ajustan con `MINOS_AUTH__MAX_FAILED_LOGINS`, `__LOCKOUT`,
`__ACCOUNT_MAX_FAILED_LOGINS`, `__ACCOUNT_WINDOW`, `__IP_MAX_FAILED_LOGINS`, `__IP_WINDOW` y
`__SECURITY_ALERTS_PER_HOUR` en `.env`.
Desactivar una cuenta o cambiarle la contraseña cierra sus sesiones al momento; las peticiones que cambian datos y el
WebSocket se rechazan si vienen de otro sitio. Con `AUTH_MODE=off` no se pide contraseña, solo en development.

### Selector de objetivos

El tablero ya no descarga todos los objetivos al abrir: el selector del encabezado busca en el servidor por nombre o
alias, sin importar mayúsculas ni acentos, por inicio de palabra. Agrupa por tipo, filtra por tipo y por dados de baja,
recuerda los 6 más recientes y carga más al bajar, así que sirve igual con diez objetivos que con miles. Se abre con
Ctrl+K (⌘K en Mac) y en el teléfono ocupa toda la pantalla. API: `GET /api/targets/search`. La búsqueda usa la columna
`targets.search_text` (migración 0011), que se llena sola al guardar.

### Mantenimiento de objetivos

El botón "Objetivos" del encabezado lista los objetivos activos y los dados de baja, con búsqueda por nombre, alias o
RFC. Todos los roles lo ven; analistas y administradores editan, dan de baja y reactivan; solo un administrador borra.

- **Cambios**: todos los datos (nombre, tipo, alias, palabras clave, exclusiones, cuentas, fecha de nacimiento,
  nacionalidad, RFC/CURP/pasaporte). Si cambia lo que se busca, los cursores de las fuentes vuelven a empezar; si
  cambia nombre, alias, tipo o un documento, la revisión en listas negras se repite sola en menos de un minuto. No se
  permiten dos objetivos con el mismo nombre y tipo.
- **Baja** (lógica, con motivo obligatorio): deja de buscarse, de recalcularse y de revisarse en listas, y sus
  coincidencias pendientes salen de la cola de revisión, pero conserva menciones, gráficas y cuestionarios. Se puede
  corregir estando de baja y reactivar cuando se quiera.
- **Borrado definitivo**: solo de objetivos ya dados de baja, solo administradores, escribiendo el nombre para
  confirmar. Borra toda su historia; la bitácora conserva el registro.

API: `PUT /api/targets/{id}`, `POST /api/targets/{id}/deactivate` (`{"reason": "…"}`), `POST /api/targets/{id}/reactivate`,
`DELETE /api/targets/{id}` y `GET /api/targets?status=active|inactive|all`.

### Auditoría

Cada acción queda en la bitácora `audit_events` con quién, cuándo, desde qué IP y navegador, y los valores de antes y
después: inicios y cierres de sesión (también los fallidos, con el motivo, los bloqueos y los cierres por inactividad), cambios de contraseña,
altas, cambios de rol, desactivaciones y bajas de cuentas, altas, cambios, bajas (con motivo), reactivaciones y
borrados de objetivos, cuestionarios contestados, sentimientos corregidos, menciones anteriores ubicadas en el mapa,
coincidencias revisadas, listas propias cargadas, actualizadas o borradas, y descargas de la propia bitácora (23
acciones; la lista está en `minos.audit.ACTIONS`). Las cuentas creadas desde la terminal o al arrancar aparecen como "sistema". Nunca se guardan
contraseñas ni tokens.

Solo los administradores la ven (menú de la cuenta → "Auditoría"), con filtros por acción, usuario, fechas, objeto o
IP y solo fallidos, y la pueden descargar en CSV. La API no tiene forma de modificar ni borrar eventos, y el registro
sobrevive aunque se borre la cuenta o el objetivo. API: `GET /api/audit` (paginada con `?before=`) y
`GET /api/audit/export.csv`.

### Análisis general

El botón "Análisis" del encabezado cambia el tablero de un objetivo por una vista de todos los sujetos monitoreados:
ranking de los más mencionados (por sentimiento), menciones por tipo de sujeto, histórico de menciones por tipo y de
los más mencionados, y la evolución histórica del índice de riesgo (promedio por sujeto o por tipo). Todo se agrupa
por mes o por año y se filtra por tipo de sujeto y medio; los objetivos dados de baja (`enabled = false`) quedan
fuera salvo que se marque "Incluir dados de baja". Los meses se cortan en la zona `MINOS_TIMEZONE`
(por omisión `America/Mexico_City`). API: `GET /api/analytics/mentions?granularity=month|year&since=AAAA-MM&until=…
&kind=…&source=…&top=10&includeInactive=false`.

### Historial por objetivo

Dentro de "Análisis", el selector "Objetivo" (o "Ver historial" en el ranking) muestra el historial de un solo objetivo,
activo o dado de baja: totales por sentimiento y acusaciones graves, menciones en el tiempo, menciones por medio, índice
de riesgo promedio y máximo, y el detalle por periodo. Se agrupa por día (7, 30, 90 o 180 días), mes o año y se filtra
por medio; el índice siempre considera todos los medios. API: `GET /api/analytics/targets/{id}/history?granularity=day|month|year&days=30&since=…&until=…&source=…`.
No necesita migración: se calcula con `mentions` y `risk_snapshots`.

### Nube de temas

La tarjeta "¿De qué se habla sobre…?" del tablero muestra las palabras, frases y hashtags más mencionados del objetivo.
Cuenta en cuántas menciones aparece cada término (repetirlo en una misma publicación no suma), sin palabras vacías en
español, inglés y francés (`backend/minos/topics/stopwords.py`), sin enlaces ni cuentas y sin el nombre, alias o cuentas
del propio objetivo. Rojo: más de la mitad de sus menciones son negativas; verde: positivas; azul: lo demás. Se filtra
por periodo (24 h a un año) y sentimiento, y al tocar un término se ve su detalle. Se calcula al momento con las 5,000
menciones más recientes del periodo, sin migración. La nube se acomoda con código propio (`web/lib/wordcloud.ts`).
API: `GET /api/targets/{id}/topics?days=30&source=…&sentiment=…&limit=80`.

### Mapa de menciones

La tarjeta "¿Desde dónde se habla de…?" del tablero de cada objetivo muestra un mapa de México (por estado) o del
mundo (por país), con ciudades como puntos del tamaño de sus menciones y del color de su proporción de negativas.
Cada mención se ubica al guardarse con un nomenclátor local (`minos.geo`, sin servicios externos), usando la pista
más confiable que dé la fuente: geoetiqueta (X, rara vez), ubicación escrita en el perfil (X), país del canal
(YouTube), comunidad (Reddit) o sede del medio (Noticias, por dominio o nombre). Si no hay ninguna, se usa el lugar
que más se nombra en el texto, que dice de qué lugar trata y no desde dónde se escribió; el tablero permite separar
"origen" de "lugar mencionado". Bluesky, Facebook e Instagram no comparten ubicación. Se configura con
`MINOS_INGESTION__GEO__ENABLED`, `__DEFAULT_COUNTRY` (país para homónimos como León o Mérida, `MX`) y `__FROM_TEXT`.
API: `GET /api/targets/{id}/geo?days=30&basis=all|origin|text&source=…`. Las menciones guardadas antes del mapa se
ubican con el botón de la tarjeta (`POST /api/targets/{id}/geo/locate`) o con `python -m minos.geo.backfill`.

## Avisos de alertas

Las alertas se ven en vivo en el tablero. Además se avisan por los canales configurados (vacío = apagado):

| Canal | Variables | Notas |
| --- | --- | --- |
| Navegador | botón "Activar avisos" del tablero | Aviso del sistema para el objetivo que se está viendo, con la pestaña abierta. |
| Correo | `ALERT_EMAIL_*` (SMTP) | STARTTLS en 587, TLS directo en 465. |
| Webhook | `ALERT_WEBHOOK_URLS`, `ALERT_WEBHOOK_SECRET` | JSON con `text` (lo entienden los webhooks entrantes de Slack y Teams) y `alert` con los datos. Con secreto, firma `X-Minos-Signature: sha256=HMAC`. |
| WhatsApp | `WHATSAPP_*` | WhatsApp Cloud API. Fuera de una conversación abierta Meta solo permite plantillas aprobadas: hay que crear la plantilla `minos_alerta` con tres variables, por ejemplo "Alerta minOS para {{1}}: {{2}}. {{3}}". |

Cada aviso trae el objetivo, la alerta, el índice actual, el enlace a la mención si la hay y el enlace al tablero
(`/?target=<id>`, con la dirección de `MINOS_NOTIFICATIONS__DASHBOARD_URL`). Un cambio de tendencia o un pico de
negativas se registra y avisa una sola vez cada 6 horas por objetivo (`MINOS_RISK_ENGINE__ALERT_COOLDOWN`), aunque
la condición siga activa en cada recálculo. Un canal que falla queda en el registro y no frena a los demás.

## Listas negras (screening)

Cada objetivo (persona, empresa, institución o área de gobierno) se revisa contra estas listas:

| Lista | Tipo | Frecuencia | Licencia |
| --- | --- | --- | --- |
| OFAC SDN y lista consolidada (no SDN) | Sanciones | cada 6 h | Dominio público |
| ONU, lista consolidada del Consejo de Seguridad | Sanciones | diaria | Pública, citar la fuente |
| UE, sanciones financieras consolidadas | Sanciones | diaria | Reutilización citando la fuente |
| Reino Unido, UK Sanctions List (FCDO) | Sanciones | diaria | Open Government Licence |
| EE. UU., lista consolidada de trade.gov: BIS (Entity, Denied Persons, Unverified, Military End User), DDTC (ITAR Debarred) y no proliferación del Depto. de Estado | Sanciones | diaria | Dominio público |
| Australia, lista consolidada de sanciones (DFAT) | Sanciones | diaria | Pública, citar la fuente |
| SAT, artículo 69-B (presuntos y definitivos; se omiten desvirtuados) | Fiscal | diaria | Pública |
| SAT, artículo 69 (créditos firmes y exigibles, no localizados, cancelados, sentencias) | Fiscal | diaria | Pública |
| Banco Mundial, inhabilitados (solo con `WORLDBANK_API_KEY`) | Inhabilitación | diaria | Pública, citar la fuente |
| BID, sancionados (incluye inhabilitaciones cruzadas de otros bancos; se omiten las ya terminadas) | Inhabilitación | diaria | Datos abiertos, citar la fuente |
| FBI, personas más buscadas (sin desaparecidos, víctimas ni carteles sin nombre) | Otra | diaria | Dominio público |
| Listas propias: PEP, UIF (solo sujetos obligados), SESNA… | La que se elija | al subirla | La del dueño del archivo |

- El worker descarga cada lista (`minos.watchlists.sync`); si el archivo no cambió no se procesa, y si una descarga
  falla se conserva la versión anterior y el error aparece en el tablero (botón "Listas" → pestaña "Listas"). Una
  descarga que trae menos de la mitad de los registros que había también se rechaza (probable cambio de formato).
- Verificación diaria de las fuentes (`minos.watchlists.health`): una vez al día se revisa que la dirección de cada
  lista oficial responda, entregue un archivo con el formato esperado (no una página web, que es lo que pasa cuando la
  autoridad muda el archivo), que la página pública siga existiendo, que la última descarga haya funcionado y que el
  archivo haya cambiado en los últimos 60 días (una dirección vieja puede servir un listado congelado). Si algo falla
  se avisa por correo, webhook o WhatsApp y queda en el panel de listas; un administrador puede correrla al momento
  con "Verificar ahora" (`POST /api/watchlists/health`).
- Las listas propias se suben desde el tablero (solo administradores), en CSV o JSON. La única columna obligatoria es
  el nombre (`name`/`nombre`, o `nombre(s)` + apellidos). Se usan también `alias`, `birth_date`, `nationality`, `rfc`,
  `curp`, `id_num`, `list`, `position`, `department`, `program`, `publication_date`, `status` y `location`. También
  acepta el archivo PEP separado por `|` y sin encabezado, en el orden nombre | cargo | dependencia | RFC | fecha de
  nacimiento | país | estatus (1 activo, 0 inactivo). Si una fila trae la fecha en la columna del RFC y el RFC en la de
  la fecha (pasa en unas 19 mil filas del archivo nacional), se acomodan solos. En una lista PEP los registros sin tipo
  se toman como personas.
- Archivos de la versión anterior de minOS (`lirXXXddmmaaaa.csv`: sin encabezado, todo entre comillas, una fila por
  alias): el acrónimo del nombre del archivo dice qué columnas trae (layout de "Listas Negras Totales", en
  `LEGACY_LAYOUTS`) y las filas seguidas de la misma persona se juntan con sus alias. Se pueden subir desde el panel o
  cargar todos juntos desde el servidor; se saltan los que minOS ya descarga de la fuente oficial (`--todas` los carga
  igual, `--revisar` solo muestra qué haría):
  `minos run --rm -v /root/listas:/listas migrate python -m minos.watchlists.load /listas`.
- Para descargar ya una lista oficial sin esperar su turno (cada 24 h; OFAC cada 6 h):
  `minos run --rm migrate python -m minos.watchlists.refresh eu-fsf` (sin nombres, todas). Si el servidor de la fuente
  contesta 500 o corta la conexión, la descarga y la verificación diaria reintentan dos veces antes de dar error.
- Dos formas de subir una lista propia: **lista completa** (una lista con el mismo nombre se reemplaza y quien no viene
  en el archivo sale) o **actualización** (`mode=update`: archivo solo con altas y cambios, en el mismo formato; agrega
  y actualiza sin borrar a nadie; quien deja el cargo llega con estatus 0 y pasa a "Inactivo").
- Cada fila se identifica por RFC/CURP + cargo, o por nombre + fecha de nacimiento + cargo si no trae documentos. Si la
  llave no existe pero hay exactamente una persona con el mismo RFC/CURP (o, sin documentos, el mismo nombre y fecha),
  es la misma persona con otro cargo: toma la llave nueva y sus coincidencias la siguen. Sin documentos ni fecha no se
  adivina (puede ser un homónimo).
- Cada carga queda en `watchlist_uploads` (altas, cambios de estatus, otros cambios, sin cambio, retirados) y cada
  cambio de un registro en `watchlist_changes` con su fecha: el tablero muestra el historial de cargas de cada lista
  (con el detalle en CSV) y el historial de cada persona en la ficha de la coincidencia. Si cambia el estatus de una
  coincidencia confirmada, se recalcula el índice (una coincidencia confirmada suma 20 puntos; una lista PEP, 10; una de actividad vulnerable —notarios, corredores, donatarias—, 5; un PEP inactivo pesa la mitad) y queda una alerta.
- Coincidencia (`minos.domain.screening`): nombres sin acentos, títulos ni formas jurídicas, en cualquier orden, con
  tolerancia a errores de ortografía y a un segundo apellido ausente. Dos palabras se parecen si suenan igual (clave
  fonética para el español) o difieren en una letra (de 4 letras en adelante) o dos (de 8 en adelante). "Juan" y "Julián"
  o "Martín" y "Martínez" no son iguales, ni los pares de género (Juan/Juana, Mario/María). Se reconocen hipocorísticos y
  abreviaturas (Pepe/José, Ma./María, Gpe./Guadalupe).
- Nombres comunes: cada palabra vale según cuántos registros la llevan. Si el nombre solo coincide en parte y lo que
  coincide es muy común ("Juan Pérez" contra "Juan Carlos Pérez Gómez"), pierde 5 puntos por cada bit de información que
  falte para distinguir a una persona entre todas las de las listas. La misma fecha de nacimiento completa anula esa resta.
  El candidato debe compartir al menos dos palabras con una persona.
- Se muestran las de 80 % o más. Un RFC, CURP o pasaporte igual da 100 %; un RFC distinto resta 30, una fecha
  de nacimiento distinta resta 25 y una nacionalidad distinta resta 10. Fuerte = 95 % o más con un dato extra igual.
  Los alias de baja calidad y en alfabetos no latinos no se comparan. Los países no se revisan.
- Cada objetivo se revisa en menos de un minuto al crearlo o editarlo, y otra vez cuando cambia alguna lista.
- Toda coincidencia nace pendiente y avisa como alerta. Un analista la confirma o la descarta con nota obligatoria
  (queda en la auditoría). Una descartada no vuelve a avisar salvo que el registro cambie en la lista.
- Efecto en el IRR (solo las confirmadas y vigentes): una sanción deja el índice en 85 como mínimo; fiscal,
  inhabilitación u otra suman 20; PEP suma 10 (ser PEP no es negativo, solo expone más); un "Presunto" del SAT y un PEP
  "Inactivo" pesan la mitad. Se toma la mayor de cada tipo de lista. La gráfica marca el momento de cada confirmación.
- Rutas: ver [docs/API.md](docs/API.md#listas-negras).
- Aviso legal: una coincidencia de nombre no prueba identidad; el tablero lo dice siempre. Se tratan datos personales,
  así que la finalidad debe estar en el aviso de privacidad. La lista de la UIF solo la puede usar un sujeto obligado.

## Índice de Riesgo Reputacional (IRR, 0–100)

- Medios: `M = 100 × (0.5 N + 0.3 S + 0.2 V)`. N es la negatividad ponderada por alcance, S las acusaciones graves
  y V el volumen anómalo (z/3 contra 28 días, apagado los primeros 7 días).
- Cuestionario: la fórmula exacta de minOS 1.6 (`risk-survey.ts`), con pruebas de paridad. Se contesta en el
  tablero (tarjeta "Cuestionario de riesgo"), por secciones y precargado con las últimas respuestas. Como en 1.6,
  hay que contestar todas las preguntas: una sin contestar bajaría la sección por debajo de 0. Al guardar se
  recalcula el IRR y el tablero lo recibe en vivo. Historial: `GET /api/targets/{id}/survey-responses`.
- `IRR = 0.8 M + 0.2 C`; sin cuestionario, `IRR = M`. Umbrales heredados: ≤ 25 bajo, ≤ 50 medio, > 50 alto.
- Después se suman las coincidencias confirmadas en listas negras (ver arriba).
- Los pesos se configuran con `MINOS_RISK_ENGINE__MEDIA_WEIGHT` y `MINOS_RISK_ENGINE__SURVEY_WEIGHT`. Son un punto
  de partida para calibrar con datos históricos.

## Idioma del tablero

El tablero está en español, inglés y francés. Cada persona lo elige en el menú de su cuenta (o al pie de la pantalla
de entrada); se guarda en su cuenta (`users.language`, migración 0010) y en el navegador, así que se respeta en
cualquier equipo. Sin elección, se usa el idioma del navegador y, si no es ninguno de los tres, español.

Los textos se escriben en español en el código, dentro de `t("…")`, y sus traducciones están en `web/lib/messages/`:
`ui.ts` (interfaz), `api.ts` (mensajes que manda el servidor: errores, alertas, avisos de fuentes, etiquetas) y
`survey.ts` (cuestionario de riesgo). Al agregar o cambiar un texto hay que poner su traducción;
`npm run i18n:check` (también en CI) avisa si falta alguna. Los avisos por correo, webhook y WhatsApp siguen en
español.

## Correr en local

Con Docker:

```bash
cp .env.example .env   # llena las llaves que tengas
docker compose up --build -d
```

Levanta siete servicios: `db` (PostgreSQL 16 con TimescaleDB), `redis`, `migrate` (aplica las migraciones
pendientes y termina), `nlp`, `api` (`MINOS_ROLE=api`, arranca cuando `migrate` terminó bien), `worker`
(conectores y motor de riesgo) y `web`. Para más réplicas de workers: `docker compose up -d --scale worker=3`. El tablero queda en http://localhost:3000.
`NEXT_PUBLIC_API_URL` se fija al construir la imagen `web`: para un servidor, cámbiala en `docker-compose.yml` por
la URL pública de la API.

En un servidor con dominio y HTTPS: ver [DEPLOY.md](DEPLOY.md).

Sin Docker (Python 3.12+, PostgreSQL local con usuario, clave y base `minos`):

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e nlp -e "backend[dev]"
python -m minos.migrate                         # crea o actualiza las tablas
uvicorn minos_nlp.app:app --port 8000 &
cd backend && MINOS_DEMO__ENABLED=true MINOS_NLP_URL=http://localhost:8000 uvicorn minos.main:app --port 5080
cd web && npm install && npm run dev            # http://localhost:3000
```

## Migraciones

El esquema vive en `backend/minos/migrations` (Alembic) y viaja dentro del paquete, así que la imagen de la API no
necesita archivos extra.

```bash
python -m minos.migrate                          # aplica las pendientes (upgrade head)
python -m minos.migrate revision -m "qué cambia"  # genera una nueva a partir de los modelos de minos/db.py
python -m minos.migrate downgrade                # revierte la última
python -m minos.migrate current                  # muestra la versión de la base
```

| Versión | Qué agrega |
| --- | --- |
| 0011 | `targets.search_text` e índice, para el selector de objetivos |
| 0010 | `users.language`, idioma del tablero |
| 0009 | `watchlist_uploads` y `watchlist_changes`, historial de listas propias |
| 0008 | Ubicación de cada mención (`mentions.geo_*`) |
| 0007 | `user_sessions.last_seen_at`, cierre por inactividad |
| 0006 | Corrección de sentimiento en `mentions` |
| 0005 | Baja lógica de objetivos |
| 0004 | Listas negras y datos de identidad de los objetivos |
| 0003 | `audit_events` |
| 0002 | `users` y `user_sessions` |
| 0001 | Esquema inicial e hypertable `risk_snapshots` |

Revisa siempre la migración generada antes de subirla. Con TimescaleDB disponible, `risk_snapshots` es una
hypertable particionada por semana; en un PostgreSQL sin la extensión queda como tabla normal y todo funciona igual.

La configuración va en variables `MINOS_*` (secciones con `__`, duraciones en segundos). Por ejemplo
`MINOS_DATABASE_URL`, `MINOS_CONNECTORS__X__BEARER_TOKEN` o `MINOS_INGESTION__TICK=30`; la lista completa está en
[docs/CONFIGURACION.md](docs/CONFIGURACION.md). Con `MINOS_DEMO__ENABLED=true` la fuente `demo` genera menciones sintéticas para ver el
tablero moverse sin llaves de API.

## Pruebas

```bash
cd backend && pytest     # dominio, conectores (HTTP simulado), cuestionarios, API + pipeline + WebSocket (SQLite)
cd nlp && pytest
cd web && npm run typecheck && npm run i18n:check && npm test   # tipos, traducciones y acomodo de la nube
```

Son 254 pruebas del backend (60 necesitan PostgreSQL o Redis reales y se omiten sin ellos), 39 de `nlp` y 4 del tablero.

Con `MINOS_TEST_POSTGRES_URL=postgresql+asyncpg://...` (una base de prueba, se borra en cada corrida) también se
prueban las migraciones (que coincidan con los modelos, que suban y bajen, la hypertable) y la API sobre PostgreSQL
migrado. Las pruebas del bus usan fakeredis, o un Redis real con `MINOS_TEST_REDIS_URL=redis://...`.

CI lo hace contra TimescaleDB y Redis, y además construye el tablero y las imágenes, levanta el stack con `docker
compose`, inicia sesión y respalda y restaura una base real. Corre igual en GitLab (`.gitlab-ci.yml`, en cada merge
request y en `main`) y en GitHub (`.github/workflows/ci.yml`); si se cambia uno hay que cambiar el otro.

## Pendiente

- Políticas de retención y compresión de TimescaleDB cuando haya volumen real.
- Traducir los avisos por correo, webhook y WhatsApp; hoy salen solo en español.
- Cuestionario de perfil (PDSurvey) en el tablero, reportes PDF, app móvil con notificaciones push.
- Sancionados de la SESNA (Plataforma Digital Nacional) por su API; hoy se pueden subir como lista propia.
- Destinatarios de avisos por objetivo; hoy son los mismos para todos.
- Recuperar el scraper (Node.js/Python) y el esquema MySQL originales para comparar resultados con la versión anterior.
