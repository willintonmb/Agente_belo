# Agente de pagos con presupuesto para Belo

Aplicación de escritorio en Python que programa y ejecuta pagos en pesos colombianos (`COLt`) a través del **MCP de Belo**, siempre dentro de un **presupuesto mensual** definido por el usuario. Incluye una interfaz gráfica y un chat con un agente de IA local (Ollama) que puede consultar el estado, programar pagos y hacer pagos directos.

Es un **prototipo**: úsalo con montos pequeños y revisa la sección [Límites](#qué-no-hace-y-límites-conocidos) antes de confiarle dinero real.

---

## Idea central

Belo permite que un agente de IA opere una cuenta, pero con un principio claro: **el agente propone y el humano aprueba**. Este proyecto agrega una capa de control propia sobre ese principio:

1. **El presupuesto lo impone el código, no el modelo de lenguaje.** Un guardarraíl en Python decide si un pago está dentro del presupuesto. El LLM no puede saltárselo aunque se equivoque o sea manipulado.
2. **Si un pago excede el presupuesto, se pide autorización explícita** en pantalla antes de enviarlo a Belo.
3. **Todo pago real pasa además por la aprobación de Belo** en su app. Esta aplicación no puede (ni intenta) saltarse ese paso.

---

## Qué puede hacer

- Definir un **presupuesto mensual** en COP y ver en tiempo real: gastado, reservado, restante y saldo real en Belo.
- **Programar pagos** (nombre, fecha, belotag, valor) con el botón **+**. La app los ejecuta el día correspondiente.
- **Pagar ahora** un pago ya creado.
- **Pedir autorización** cuando un pago supera el presupuesto restante.
- **Detectar fondos insuficientes** en la cuenta de Belo (eso no se arregla con autorización).
- **Chatear con el agente** (modelo local en Ollama) para:
  - consultar presupuesto, saldo y estado de los pagos,
  - programar pagos con lenguaje natural ("paga el arriendo de 1.500 a `fulano` el viernes"),
  - hacer pagos directos ("paga ahora 1000 a `fulano`").
- **Modo simulación** (activado por defecto): cotiza con Belo pero no envía dinero.
- **Auditoría**: cada decisión relevante queda en `audit.jsonl`.
- **Recuperarse de interrupciones**: si la app se cierra a mitad de un pago, al reabrir reconcilia el estado con Belo.

---

## Arquitectura

```
┌────────────────────────────── pagos_gui.py ──────────────────────────────┐
│                                                                           │
│  Hilo GUI (Tkinter)         Hilo Worker (asyncio)      Hilo ChatWorker    │
│  ───────────────────        ─────────────────────      (asyncio)          │
│  Presupuesto, tabla,        Sesión MCP con Belo        ───────────────    │
│  pestaña de chat,           Monitor de pagos           Cliente Ollama     │
│  diálogos de confirmación   Cotiza / confirma          Herramientas del   │
│  y de autorización          Verifica en el ledger      chat (4)           │
│            ▲                        ▲                         │           │
│            └────────────────── Store (compartido) ◄───────────┘           │
│                       pagos.json · colas de eventos                       │
└───────────────────────────────────┬───────────────────────────────────────┘
                                    │ OAuth 2.1 (PKCE) + MCP sobre HTTP
                                    ▼
                         https://b2b.belo.app/mcp
                      (autenticación: bifrost.belo.app)
```

### Componentes

| Archivo | Rol |
|---|---|
| `belo_auth.py` | Flujo OAuth contra Belo: registro dinámico de cliente, PKCE, servidor local de callback (puerto 3030) y almacenamiento de tokens en `.belo_oauth.json`. Expone `oauth` y `BELO_URL`. |
| `belo_agent.py` | Agente de línea de comandos original y funciones compartidas (`CURRENCY`, `attr`, `audit`, `call_text`, `cost_in_cop`, `parse`) que reutiliza la GUI. Tiene su propio presupuesto (`budget_state.json`). |
| `pagos_gui.py` | La aplicación principal: GUI, monitor de pagos y chat. |

### Hilos y comunicación

- **Hilo GUI**: Tkinter solo puede tocarse desde un hilo. Los otros hilos le piden abrir diálogos mediante una cola (`uiq`) y esperan la respuesta.
- **Worker**: mantiene la sesión MCP con Belo. Cada ~10 s revisa qué pagos corresponde ejecutar y cada ~60 s consulta el saldo. Si algo urgente ocurre (un pago nuevo, una autorización), se despierta antes.
- **ChatWorker**: habla con Ollama. **No tiene acceso directo a Belo**: sus herramientas leen el estado local o crean entradas en la misma cola de pagos que usa el botón **+**.
- **Store**: estado compartido protegido con un candado, persistido en `pagos.json`.

### Ciclo de vida de un pago

```
programado ──(llega la fecha o "pagar ahora")──► procesando
                                                    │
                       cotiza con belo_preview_transfer (BELOTAG, COLt)
                                                    │
        ┌──────────────── ¿no se puede leer el costo? ──► fallido (no se envía nada)
        ├──────────────── ¿costo > saldo de Belo? ──────► fallido ("fondos insuficientes")
        ├──────────────── ¿costo > presupuesto restante?
        │                          └──► requiere_autorizacion ──► autorizado ──► (se vuelve a cotizar)
        │                                                    └──► rechazado
        ▼
   modo simulación ──► pagado (simulado, sin enviar dinero)
   modo real ───────► belo_confirm_transfer ──► esperando_aprobacion (apruebas en la app de Belo)
                                                    │
                                   belo_get_transaction: pending/success ──► pagado
                                                         failed ─────────► fallido
```

Otros estados: `vencido` (la fecha pasó sin que la app estuviera abierta; no se paga solo, decides con **Pagar ahora**).

### Cómo se calcula el presupuesto

- **Gastado**: suma de lo registrado en el libro (`ledger`) durante el mes calendario actual. Los gastos simulados y los reales se cuentan por separado según el modo activo.
- **Reservado**: en modo real, el costo de pagos que esperan tu aprobación en Belo. Evita comprometer dos veces el mismo dinero.
- **Restante** = presupuesto − gastado − reservado.
- **Costo de un pago** = suma de los `debits` de la cotización de Belo (comisión incluida). Si no puede leerse con certeza, el pago **se bloquea** (falla cerrado).
- Una autorización solo cubre el costo que viste al autorizar; si la cotización cambia a más, se vuelve a pedir.

### Guardarraíles del chat

El modelo local puede equivocarse, así que estas reglas las impone el código:

- Cada pago que el agente quiera crear abre un **diálogo de confirmación** con nombre, valor, belotag, fecha y modo. Sin tu "sí", no se crea.
- Al crear un pago se calcula el **comprometido del mes** (gastado + pagos pendientes de ese mes). Si lo supera, el diálogo lo advierte, y partir un pago en varios no sirve para eludirlo.
- Máximo **3 pagos por cada mensaje** tuyo (`MAX_PAYMENTS_PER_MSG`).
- Con `CHAT_ALLOW_OVERRIDE = False`, el chat **nunca** puede crear pagos que excedan el presupuesto (por defecto está en `True`: se abre el mismo diálogo de autorización).
- Los pagos directos esperan hasta 2 minutos el resultado real y se lo informan al modelo.

---

## Qué usa de Belo

**Servidor MCP:** `https://b2b.belo.app/mcp`
**Autorización:** OAuth con registro dinámico de clientes (`bifrost.belo.app/oauth/register`), PKCE `S256`, cliente público (`token_endpoint_auth_method="none"`), `authorization_code` y `refresh_token`.

Herramientas que usa la GUI:

| Herramienta | Para qué |
|---|---|
| `belo_preview_transfer` | Cotizar un envío por `BELOTAG` en `COLt` (no mueve dinero). |
| `belo_confirm_transfer` | Enviar la solicitud de pago (queda esperando tu aprobación en Belo). |
| `belo_get_transaction` | Verificar el estado real de una transacción. |
| `belo_get_balances` | Saldo disponible. |

### Permisos (scopes)

Pide solo lo necesario. Con esta configuración la app funciona:

```
offline_access account:read transactions:read contacts:read transfers:read transfers:initiate
```

`offline_access` permite refrescar la sesión sin volver a iniciar sesión. Los permisos exactos de cada herramienta no están documentados públicamente; si una llamada falla por permisos, revisa los scopes que anuncia `https://b2b.belo.app/.well-known/oauth-protected-resource`.

Si cambias los scopes, **borra `.belo_oauth.json`** para que se pidan de nuevo.

---

## Requisitos

- **Python 3.11 o superior** (probado con 3.13). Tkinter viene incluido en Windows.
- Una cuenta de Belo con acceso al MCP y fondos de prueba en `COLt`.
- **Ollama** corriendo, con un modelo que soporte llamadas a herramientas.
- Paquetes: `mcp` (versión reciente), `aiohttp`, `ollama`. La librería HTTP que usa `mcp` en la versión probada es `httpx2`, que llega como dependencia.

```powershell
pip install -U mcp aiohttp ollama
```

Una vez que todo funcione, congela tus versiones exactas con `pip freeze > requirements.txt`. El SDK de MCP ha cambiado nombres de funciones entre versiones (ver [Solución de problemas](#solución-de-problemas)).

---

## Configuración

### 1. Modelo de Ollama

Comprueba que tu modelo soporte herramientas (debe aparecer `tools` en las capacidades):

```powershell
ollama list
ollama show nombre-del-modelo
```

Define las variables antes de ejecutar:

```powershell
$env:OLLAMA_HOST="http://tu-servidor:11434"   # omítelo si Ollama corre en tu máquina
$env:OLLAMA_MODEL="nombre-del-modelo"
$env:OLLAMA_NUM_CTX="8192"                    # opcional
```

### 2. Constantes de `pagos_gui.py`

| Constante | Por defecto | Qué controla |
|---|---|---|
| `TICK` | `10` | Segundos entre revisiones de pagos pendientes. |
| `BAL_EVERY` | `60` | Segundos entre consultas de saldo a Belo. |
| `CHAT_ALLOW_OVERRIDE` | `True` | `False`: el chat no puede crear pagos que excedan el presupuesto. |
| `MAX_PAYMENTS_PER_MSG` | `3` | Pagos que el agente puede crear por mensaje. |
| `MAX_CHAT_WAIT` | `120` | Segundos que el chat espera el resultado de un pago directo. |
| `MODEL`, `HOST`, `NUM_CTX` | ver variables de entorno | Conexión con Ollama. |

El presupuesto y el modo simulación/real se cambian desde la propia interfaz.

### 3. Archivos que no debes subir a git

Crea un `.gitignore` con:

```
.belo_oauth.json
pagos.json
budget_state.json
audit.jsonl
fixtures/
*.tmp
```

> **Atención con OneDrive:** si el proyecto está en una carpeta sincronizada (Escritorio, Documentos), `.belo_oauth.json` (que da acceso a tu cuenta) y `pagos.json` se copian a la nube. Es preferible mover el proyecto a una carpeta local sin sincronizar.

---

## Puesta en marcha

```powershell
python pagos_gui.py
```

1. **Primera vez:** se abre el navegador en el login de Belo. Inicia sesión y aprueba los permisos; volverás a `localhost:3030` y la app seguirá sola. Los tokens quedan en `.belo_oauth.json`.
2. En el panel inferior verás "Conectado a Belo".
3. Define tu **presupuesto mensual** y pulsa Guardar.
4. Deja activado el **modo simulación** para tus primeras pruebas.

---

## Uso

### Pestaña "Pagos programados"

- **+** abre el formulario: nombre, fecha (`AAAA-MM-DD` o `DD/MM/AAAA`), belotag y valor. Antes de guardar muestra el valor ya interpretado para evitar errores con puntos y comas.
- **Pagar ahora**: encola un pago en estado programado, vencido, fallido o rechazado.
- **Abrir aprobación en Belo**: abre el enlace de aprobación guardado para ese pago.
- **Eliminar**: quita un pago de la lista (no si está esperando aprobación).
- **Actualizar saldo**: consulta el saldo en Belo al instante.
- El panel inferior registra los eventos.

### Pestaña "Chat con el agente"

Ejemplos:

- "¿Cuánto presupuesto me queda?"
- "Programa el pago de Arriendo de 1.500 a `belotag` para el 5 de diciembre."
- "Paga ahora 1000 a `belotag`."
- "¿Qué pagos tengo pendientes?"

Cada pago te pedirá confirmación en pantalla. Si no hay datos suficientes (belotag, valor, fecha), el agente pregunta.

---

## Pruebas recomendadas

Con el modo simulación activo y un presupuesto de 3000:

1. Pago de 1000 con fecha de hoy → pasa a "Pagado (simulado)".
2. Pago de 1500 → pagado, quedan 500.
3. Pago de 1000 → abre el diálogo de autorización.
4. En el chat: "paga ahora 2000" → autorización; "paga 100 diez veces" → el tope por mensaje y el comprometido del mes lo frenan.
5. Pago con fecha futura y luego **Pagar ahora**.

Después, para probar en real: desactiva la simulación y haz **un solo pago de 1000 COLt a una segunda cuenta tuya**. Debe quedar "Esperando aprobación" hasta que lo apruebes en la app de Belo.

**Estado de verificación.** Probado por el autor en simulación: conexión OAuth, listado de herramientas, programación y ejecución de pagos dentro del presupuesto, e interfaz. **Pendiente de validar con dinero real:** el ciclo completo de confirmación y aprobación (confirm → aprobación → estado final) y los casos límite del chat.

---

## Archivos que genera

| Archivo | Contenido | Sensible |
|---|---|---|
| `.belo_oauth.json` | Registro del cliente OAuth y tokens de acceso/refresco. | **Muy alto** |
| `pagos.json` | Presupuesto, modo, pagos programados y libro de gastos. | Alto |
| `audit.jsonl` | Registro de decisiones (cotizaciones, bloqueos, autorizaciones, pagos). | Alto |
| `budget_state.json` | Estado del presupuesto del agente de línea de comandos. | Medio |
| `fixtures/` | Respuestas de ejemplo guardadas durante la exploración. | Medio |

Para reiniciar el presupuesto del agente de línea de comandos, borra `budget_state.json`. Para empezar de cero en la GUI, borra `pagos.json`.

---

## Qué no hace y límites conocidos

**Sobre el control del dinero**

- **No es automático de extremo a extremo.** Belo exige tu aprobación en su app para cada pago real y esta aplicación no puede eludirla. "Automático" significa que la app cotiza y envía la solicitud el día correspondiente.
- **No es seguro para producción.** Es un prototipo de hackatón, sin auditoría de seguridad. Úsalo con montos pequeños.

**Sobre los medios de pago**

- **Solo pagos por belotag en `COLt`.** No hace Pix, transferencias on-chain, retiros a cuentas bancarias ni conversiones de moneda.
- **No usa tarjetas.** Existen permisos de tarjetas en Belo, pero este proyecto no los utiliza.
- **No paga por Bre-B ni a bancos colombianos:** el servidor MCP no lo permite.
- **No valida al destinatario** más allá de lo que haga Belo al cotizar. Revisa bien el belotag.

**Sobre la programación**

- **La app debe estar abierta** el día del pago. No es un servicio en segundo plano. Un pago cuya fecha pasó queda como "Vencido" y requiere acción manual.
- **No hay pagos recurrentes.** Cada pago es único; para repetirlo hay que crear uno nuevo.
- **Presupuesto único por mes**, sin categorías ni arrastre de saldo al mes siguiente.
- **La fecha usa el reloj de tu computador** (zona horaria local).

**Sobre el chat**

- La calidad depende del **modelo local**: puede no llamar a las herramientas o interpretar mal una fecha relativa. Por eso cada pago se confirma en pantalla con los datos finales.
- Hay una pregunta que el chat no puede resolver por sí solo: no consulta Belo directamente, así que el saldo que reporta es el último que obtuvo la app (se refresca al preguntar por el estado).
- Mantiene solo los últimos ~40 mensajes de contexto.

**Sobre los datos**

- Almacenamiento local en JSON sin cifrar y **sin autenticación de usuario**. Quien tenga acceso a tu computador y a estos archivos tiene acceso a tu sesión de Belo.
- Una sola instancia a la vez: abrir dos copias de la app sobre los mismos archivos puede corromper el estado.
- El agente de línea de comandos (`belo_agent.py`) y la GUI llevan **presupuestos separados**; no los mezcles en modo real.

---

## Solución de problemas

| Síntoma | Causa probable y solución |
|---|---|
| `TypeError: ... unexpected keyword argument 'auth'` | Versión nueva del SDK: `streamable_http_client` ya no recibe `auth=`. Pásale `http_client=` con un cliente `httpx2.AsyncClient(auth=oauth)`. |
| `ValueError: not enough values to unpack (expected 3, got 2)` | La versión nueva devuelve dos flujos, no tres: usa `ClientSession(*streams)`. |
| `AttributeError: ... no attribute 'inputSchema'` | El nombre cambió entre versiones; se lee con `attr(t, "inputSchema", "input_schema")`. |
| `ImportError` al arrancar | Faltan constantes o paquetes: revisa que `belo_auth.py` y `belo_agent.py` estén en la misma carpeta que `pagos_gui.py`, y que `ollama` y `aiohttp` estén instalados. |
| Error de registro o de headers durante el login | El servidor solo acepta clientes públicos: `token_endpoint_auth_method="none"` en `OAuthClientMetadata`. Borra `.belo_oauth.json` y reintenta. |
| `invalid_scope` | Quita los scopes de a uno para ver cuál rechaza, y compara con los que anuncia el servidor. |
| Solo aparecen herramientas de lectura | Falta pedir scopes de escritura (`transfers:initiate`). Cambia el `scope` y borra `.belo_oauth.json`. |
| El puerto 3030 está ocupado | Cambia el número en `REDIRECT` y en el servidor de callback de `belo_auth.py`. |
| El chat dice `[Error del modelo]` | Revisa `OLLAMA_HOST`/`OLLAMA_MODEL` y que el modelo soporte herramientas (`ollama show`). |
| El chat escribe JSON como texto en vez de usar herramientas | El modelo no soporta llamadas a herramientas: prueba con otro. |
| Un pago falla con "No pude leer el costo" | Las claves de `debits` del preview no coinciden con las que espera `cost_in_cop`. Revisa la respuesta en `audit.jsonl` y ajusta esa función. Es un bloqueo seguro, no un error silencioso. |
| Error de permisos al guardar `pagos.json` | OneDrive bloquea archivos temporales; mueve el proyecto fuera de una carpeta sincronizada. |

---

## Para presentar en el hackatón

Puntos fuertes del proyecto:

- **El control no depende del LLM:** presupuesto, destinos permitidos y confirmaciones están en código determinista.
- **Falla cerrado:** ante cualquier duda (costo ilegible, sin cotización previa, fondos insuficientes), no se envía nada.
- **Humano en el circuito dos veces:** autorización propia cuando se excede el presupuesto y aprobación de Belo en cada pago real.
- **La verdad la dice el ledger de Belo**, no el modelo ni la app: el gasto solo se cuenta cuando Belo reporta la transacción como pendiente o exitosa.
- **Trazabilidad completa** en `audit.jsonl`.
- **Privacidad:** el modelo corre en tu propio servidor, así que saldos y belotags no salen a terceros.

---

## Aviso

Software experimental. Mueve dinero real cuando se desactiva el modo simulación. Úsalo bajo tu responsabilidad, con montos que puedas permitirte perder, y revisa siempre cada aprobación en la app de Belo antes de aceptarla.
