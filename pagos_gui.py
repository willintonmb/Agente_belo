import asyncio, concurrent.futures, copy, json, os, queue, re, threading, time, uuid, webbrowser
import tkinter as tk
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from tkinter import messagebox, ttk

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from ollama import AsyncClient

from belo_auth import oauth, BELO_URL
from belo_agent import CURRENCY, attr, audit, call_text, cost_in_cop, parse

DATA = Path("pagos.json")
HOST = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
MODEL = os.environ.get("OLLAMA_MODEL", "gpt-oss:20b")    # pon aquí el nombre exacto de tu modelo
NUM_CTX = int(os.environ.get("OLLAMA_NUM_CTX", "8192"))
MAX_STEPS = 8
TICK = 10                    # segundos entre revisiones
BAL_EVERY = 60               # segundos entre consultas de saldo
CHAT_ALLOW_OVERRIDE = True   # False: el chat nunca puede crear pagos que excedan el presupuesto
MAX_PAYMENTS_PER_MSG = 3     # pagos que el agente puede crear por cada mensaje del usuario
MAX_CHAT_WAIT = 120          # segundos que el chat espera el resultado de un pago directo

STATUS = {
    "programado": "Programado", "vencido": "Vencido", "requiere_autorizacion": "Requiere autorización",
    "autorizado": "Autorizado", "procesando": "Procesando", "esperando_aprobacion": "Esperando aprobación en Belo",
    "pagado": "Pagado", "fallido": "Fallido", "rechazado": "Rechazado",
}
RETRYABLE = {"programado", "vencido", "fallido", "rechazado"}
LOCKED = {"procesando", "esperando_aprobacion"}
UNPAID = {"programado", "vencido", "requiere_autorizacion", "autorizado", "procesando", "esperando_aprobacion"}


# ---------- utilidades ----------
def cop(x):
    x = Decimal(x)
    s = f"{x:,.0f}" if x == x.to_integral_value() else f"{x:,.2f}"
    return "$" + s.replace(",", "X").replace(".", ",").replace("X", ".")


def parse_amount(s, allow_zero=False):
    s = s.strip().replace("$", "").replace(" ", "")
    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d+)?", s):      # 1.500 o 1.500,50
        s = s.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d+([.,]\d+)?", s):                # 1500 o 1500,5
        s = s.replace(",", ".")
    else:
        raise ValueError("Valor inválido. Ejemplos: 1500, 1.500 o 1500,50")
    v = Decimal(s)
    if v < 0 or (v == 0 and not allow_zero):
        raise ValueError("El valor debe ser mayor que cero")
    return v


def to_amount(v):
    """Montos que llegan del modelo: pueden venir como número o como texto."""
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        d = Decimal(str(v))
        if d <= 0:
            raise ValueError("El valor debe ser mayor que cero")
        return d
    return parse_amount(str(v))


def parse_date(s):
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except ValueError:
            pass
    raise ValueError("Fecha inválida. Usa AAAA-MM-DD o DD/MM/AAAA")


def flatten(exc):
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(flatten(e) for e in exc.exceptions)
    return f"{type(exc).__name__}: {exc}"


# ---------- estado compartido (GUI, worker de pagos y worker del chat) ----------
class Store:
    def __init__(self):
        self.lock = threading.RLock()
        raw = json.loads(DATA.read_text(encoding="utf-8")) if DATA.exists() else {}
        self.d = {"budget": raw.get("budget", "0"), "dry_run": raw.get("dry_run", True),
                  "payments": raw.get("payments", []), "ledger": raw.get("ledger", [])}
        self.balance = None
        self.want_balance = False
        self.wake = False                  # despierta al monitor sin esperar el ciclo
        self.logq = queue.Queue()          # mensajes del panel de eventos
        self.chatq = queue.Queue()         # (quién, texto) hacia la pestaña de chat
        self.uiq = queue.Queue()           # (función, future): diálogos que debe abrir el hilo de la GUI
        self.chat_busy = False

    def save(self):
        with self.lock:
            text = json.dumps(self.d, ensure_ascii=False, indent=1)
            tmp = DATA.with_suffix(".tmp")
            try:
                tmp.write_text(text, encoding="utf-8")
                tmp.replace(DATA)
            except PermissionError:        # OneDrive a veces bloquea el reemplazo
                DATA.write_text(text, encoding="utf-8")

    def log(self, msg):
        self.logq.put(f"{datetime.now():%H:%M:%S}  {msg}")

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.d)

    def get(self, pid):
        with self.lock:
            for p in self.d["payments"]:
                if p["id"] == pid:
                    return copy.deepcopy(p)

    def update(self, pid, **kw):
        with self.lock:
            for p in self.d["payments"]:
                if p["id"] == pid:
                    p.update(kw)
            self.save()

    def add_payment(self, name, when, belotag, amount, source="manual", force=False, note=""):
        with self.lock:
            pid = uuid.uuid4().hex[:8]
            self.d["payments"].append({"id": pid, "name": name, "date": when, "belotag": belotag,
                                       "amount": str(amount), "status": "programado", "note": note,
                                       "source": source, "force": force})
            self.save()
            return pid

    def delete(self, pid):
        with self.lock:
            self.d["payments"] = [p for p in self.d["payments"] if p["id"] != pid]
            self.save()

    def set_budget(self, v):
        with self.lock:
            self.d["budget"] = str(v)
            self.save()

    def set_dry_run(self, v):
        with self.lock:
            self.d["dry_run"] = bool(v)
            self.save()

    def record_spend(self, pid, name, cost, txid, sim):
        with self.lock:
            if any(e["txid"] == txid for e in self.d["ledger"]):
                return
            self.d["ledger"].append({"payment_id": pid, "name": name, "cost": str(cost), "txid": txid,
                                     "ts": datetime.now().isoformat(timespec="seconds"), "sim": sim})
            self.save()

    def spent(self):
        ym = date.today().strftime("%Y-%m")
        with self.lock:
            return sum((Decimal(e["cost"]) for e in self.d["ledger"]
                        if e["ts"][:7] == ym and e["sim"] == self.d["dry_run"]), Decimal(0))

    def held(self):
        with self.lock:
            if self.d["dry_run"]:
                return Decimal(0)
            return sum((Decimal(p["cost"]) for p in self.d["payments"]
                        if p["status"] == "esperando_aprobacion" and p.get("cost")), Decimal(0))

    def remaining(self):
        return Decimal(self.d["budget"]) - self.spent() - self.held()

    def month_commitment(self, ym):
        """Gastado en ese mes + pagos pendientes con fecha en ese mes."""
        with self.lock:
            paid = sum((Decimal(e["cost"]) for e in self.d["ledger"]
                        if e["ts"][:7] == ym and e["sim"] == self.d["dry_run"]), Decimal(0))
            pend = sum((Decimal(p["amount"]) for p in self.d["payments"]
                        if p["status"] in UNPAID and p["date"][:7] == ym), Decimal(0))
            return paid + pend


# ---------- worker: conexión con Belo y monitor de pagos ----------
class Worker(threading.Thread):
    def __init__(self, store):
        super().__init__(daemon=True)
        self.store = store

    def run(self):
        asyncio.run(self.main())

    async def main(self):
        while True:
            try:
                async with httpx2.AsyncClient(auth=oauth, follow_redirects=True,
                                              timeout=httpx2.Timeout(30.0, read=120.0)) as http:
                    async with streamable_http_client(BELO_URL, http_client=http) as streams:
                        async with ClientSession(*streams) as mcp:
                            self.store.log("Conectando con Belo (si se abre el navegador, inicia sesión)…")
                            await mcp.initialize()
                            await self.verify_tools(mcp)
                            self.store.log("Conectado a Belo.")
                            await self.recover(mcp)
                            last_bal = 0.0
                            while True:
                                await self.tick(mcp)
                                if self.store.want_balance or time.monotonic() - last_bal >= BAL_EVERY:
                                    self.store.want_balance = False
                                    await self.fetch_balance(mcp)
                                    last_bal = time.monotonic()
                                for _ in range(TICK * 4):          # duerme, pero despierta si hay algo urgente
                                    if self.store.wake:
                                        break
                                    await asyncio.sleep(0.25)
                                self.store.wake = False
            except Exception as e:
                self.store.log(f"Conexión con Belo interrumpida: {flatten(e)[:300]}. Reintento en 15 s.")
                await asyncio.sleep(15)

    async def verify_tools(self, mcp):
        tools = {t.name: t for t in (await mcp.list_tools()).tools}
        need = ["belo_preview_transfer", "belo_confirm_transfer", "belo_get_transaction", "belo_get_balances"]
        missing = [n for n in need if n not in tools]
        if missing:
            raise RuntimeError(f"Faltan herramientas en Belo (¿scopes?): {missing}")
        schema = attr(tools["belo_preview_transfer"], "inputSchema", "input_schema", default={}) or {}
        props = set(schema.get("properties", {}))
        wanted = {"address", "addressType", "currency", "quoteAmount"}
        if not wanted <= props:
            raise RuntimeError(f"belo_preview_transfer no tiene los parámetros {sorted(wanted - props)}; "
                               f"tiene {sorted(props)}")

    async def recover(self, mcp):
        """Pagos que quedaron a medias si la app se cerró."""
        for p in self.store.snapshot()["payments"]:
            if p["status"] != "procesando":
                continue
            if p.get("confirm_sent"):
                self.store.update(p["id"], status="esperando_aprobacion",
                                  note="Se interrumpió; verificando el estado en Belo")
            else:
                self.store.update(p["id"], status="programado", note="Se interrumpió antes de enviar; se reintentará")

    async def fetch_balance(self, mcp):
        d = parse(await call_text(mcp, "belo_get_balances", {}))
        for b in d.get("data") or []:
            if b.get("currencyCode") == CURRENCY:
                self.store.balance = Decimal(b["available"])
                return self.store.balance
        return None

    async def tick(self, mcp):
        s, today = self.store, date.today().isoformat()
        for p in s.snapshot()["payments"]:
            if p["status"] == "esperando_aprobacion":
                await self.check_status(mcp, p["id"])
        for p in s.snapshot()["payments"]:
            if p["status"] == "programado" and p["date"] < today and not p.get("force"):
                s.update(p["id"], status="vencido", note="La fecha ya pasó; usa 'Pagar ahora' si aún quieres pagarlo")
                s.log(f"'{p['name']}' venció sin pagarse (la app no estaba abierta o no hubo conexión).")
        for p in s.snapshot()["payments"]:
            if p["status"] == "autorizado" or (p["status"] == "programado"
                                               and (p.get("force") or p["date"] == today)):
                await self.safe_process(mcp, p["id"])

    def fail(self, pid, msg):
        p = self.store.get(pid)
        self.store.update(pid, status="fallido", note=msg)
        self.store.log(f"❌ '{p['name']}': {msg}")
        audit("gui_pago_fallido", payment=p["name"], motivo=msg)

    async def safe_process(self, mcp, pid):
        prev = self.store.get(pid)["status"]
        try:
            await self.process(mcp, pid)
        except Exception as e:
            p = self.store.get(pid)
            if p.get("confirm_sent"):
                self.store.update(pid, status="esperando_aprobacion",
                                  note="Estado incierto tras un error; se verifica solo")
            else:
                n = p.get("attempts", 0) + 1
                if n >= 3:
                    self.fail(pid, f"Error repetido: {flatten(e)[:200]}")
                else:
                    self.store.update(pid, status=prev, attempts=n, note="Error temporal; se reintentará")
            raise                      # el bucle principal reconecta

    async def process(self, mcp, pid):
        s = self.store
        p = s.get(pid)
        authorized = p["status"] == "autorizado"
        s.update(pid, status="procesando", force=False, confirm_sent=False, note="Cotizando…")
        args = {"address": p["belotag"], "addressType": "BELOTAG",
                "currency": CURRENCY, "quoteAmount": str(p["amount"])}
        text = await call_text(mcp, "belo_preview_transfer", args)
        if text.startswith("ERROR"):
            return self.fail(pid, f"Cotización rechazada por Belo: {text[7:300]}")
        d = parse(text)
        txid, cost = d.get("id"), cost_in_cop(d)
        if not txid or cost is None:
            return self.fail(pid, "No pude leer el costo de la cotización; no se envió nada")
        s.update(pid, tx_id=txid, cost=str(cost), attempts=0)

        bal = await self.fetch_balance(mcp)
        if bal is not None and cost > bal:
            return self.fail(pid, f"Fondos insuficientes en Belo: necesitas {cop(cost)} y tienes {cop(bal)}")

        remaining = s.remaining()
        if cost > remaining and not (authorized and cost <= Decimal(p.get("authorized_amount", "0"))):
            if p.get("source") == "chat" and not CHAT_ALLOW_OVERRIDE:
                return self.fail(pid, f"Excede el presupuesto restante ({cop(remaining)}); "
                                      "los pagos del chat no pueden pedir autorización")
            s.update(pid, status="requiere_autorizacion", need=str(cost),
                     note=f"Excede el presupuesto restante ({cop(remaining)}) por {cop(cost - remaining)}")
            s.log(f"🔒 '{p['name']}' necesita tu autorización (excede el presupuesto).")
            return

        if s.d["dry_run"]:
            s.record_spend(pid, p["name"], cost, txid, sim=True)
            s.update(pid, status="pagado", note="Simulado: no se envió dinero")
            s.log(f"💸 [SIMULADO] '{p['name']}' {cop(cost)} a {p['belotag']}")
            audit("gui_pago_simulado", payment=p["name"], costo=str(cost))
            return

        s.update(pid, confirm_sent=True, note="Enviando a Belo…")
        text = await call_text(mcp, "belo_confirm_transfer", {"transactionId": txid})
        urls = re.findall(r"https?://[^\s\"'\\<>]+", text)
        if urls:
            s.update(pid, approval_url=urls[0])
        audit("gui_confirm", payment=p["name"], txid=txid, resultado=text[:1500])
        await self.check_status(mcp, pid)
        if s.get(pid)["status"] == "procesando":
            if text.startswith("ERROR"):
                return self.fail(pid, f"Belo rechazó la confirmación: {text[7:300]}")
            s.update(pid, status="esperando_aprobacion", note="Aprueba el pago en la app de Belo")
            s.log(f"📲 '{p['name']}': aprueba el pago en la app de Belo.")

    async def check_status(self, mcp, pid):
        s, p = self.store, self.store.get(pid)
        if not p.get("tx_id"):
            return
        d = parse(await call_text(mcp, "belo_get_transaction", {"transactionId": p["tx_id"]}))
        st = d.get("status")
        if st in ("pending", "success"):
            s.record_spend(pid, p["name"], Decimal(p["cost"]), p["tx_id"], sim=False)
            s.update(pid, status="pagado", note="Completado en Belo" if st == "success" else "Aprobado; en proceso en Belo")
            s.log(f"💸 Pagado '{p['name']}' {cop(p['cost'])} a {p['belotag']}")
            audit("gui_pago_ok", payment=p["name"], txid=p["tx_id"], estado=st)
        elif st == "awaiting_approval":
            if p["status"] != "esperando_aprobacion":
                s.update(pid, status="esperando_aprobacion", note="Aprueba el pago en la app de Belo")
        elif st == "failed":
            s.update(pid, status="fallido", note="Belo reporta que el pago falló o la aprobación venció")
            s.log(f"❌ '{p['name']}': Belo reporta fallo o aprobación vencida.")


# ---------- chat con el agente (Ollama) ----------
def _tool(name, desc, props=None, required=None):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props or {}, "required": required or []}}}


_PAGO_PROPS = {
    "nombre": {"type": "string", "description": "Nombre corto del pago, ej. Arriendo"},
    "belotag": {"type": "string", "description": "Belotag del destinatario, tal como lo escribió el usuario"},
    "valor": {"type": "string", "description": "Monto en pesos colombianos, solo dígitos, ej. 1500"},
}
TOOLS = [
    _tool("consultar_estado", "Devuelve presupuesto mensual, gastado, reservado, restante y saldo en Belo."),
    _tool("listar_pagos", "Lista los pagos programados y su estado."),
    _tool("programar_pago",
          "Programa un pago para una fecha (hoy o futura). La app pedirá confirmación al usuario en pantalla.",
          {**_PAGO_PROPS, "fecha": {"type": "string", "description": "Fecha en formato AAAA-MM-DD"}},
          ["nombre", "fecha", "belotag", "valor"]),
    _tool("pagar_ahora",
          "Hace un pago directo ahora mismo. La app pedirá confirmación al usuario en pantalla.",
          _PAGO_PROPS, ["nombre", "belotag", "valor"]),
]


def trim(messages, keep=40):
    if len(messages) <= keep:
        return
    cut = len(messages) - keep
    while cut < len(messages) and attr(messages[cut], "role") != "user":
        cut += 1
    del messages[:cut]


class ChatWorker(threading.Thread):
    def __init__(self, store):
        super().__init__(daemon=True)
        self.store = store
        self.ready = threading.Event()
        self.created = 0

    def run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.aq = asyncio.Queue()
        self.ready.set()
        self.loop.run_until_complete(self.main())

    def submit(self, text):                      # se llama desde el hilo de la GUI
        self.ready.wait(5)
        self.loop.call_soon_threadsafe(self.aq.put_nowait, text)

    def say(self, who, text):
        self.store.chatq.put((who, text))

    async def ask_ui(self, fn):
        """Pide al hilo de la GUI que abra un diálogo y espera la respuesta."""
        fut = concurrent.futures.Future()
        self.store.uiq.put((fn, fut))
        return await asyncio.wrap_future(fut)

    def system(self):
        return (f"Eres el asistente de pagos de esta app. Hoy es {date.today().isoformat()}. "
                "Moneda: pesos colombianos (COP). Responde en español, breve.\n"
                "- Usa las herramientas para saldos, presupuesto y estados; nunca inventes datos, belotags ni montos. "
                "Si falta un dato (nombre, fecha, belotag o valor), pregúntalo.\n"
                "- Valor: solo dígitos en pesos ('mil quinientos' = 1500). Belotag: exactamente como lo escribió el usuario. "
                "Fecha: AAAA-MM-DD; calcula 'mañana' o 'el viernes' a partir de la fecha de hoy.\n"
                "- Cuando tengas los datos, llama programar_pago (fecha futura u hoy) o pagar_ahora (pago inmediato). "
                "La app pedirá la confirmación al usuario en pantalla: no la pidas tú otra vez.\n"
                "- Si una herramienta responde RECHAZADO, ERROR o NO SE PAGÓ, explica el motivo y NO intentes eludirlo "
                "(ni partiendo el pago ni cambiando fechas).\n"
                "- Los pagos reales además se aprueban en la app de Belo.")

    async def main(self):
        client = AsyncClient(host=HOST)
        messages = []
        self.say("sys", "Hola, soy tu asistente de pagos. Puedo consultar tu presupuesto, programar pagos y hacer pagos "
                        "directos. Cada pago te pedirá confirmación en pantalla.")
        while True:
            user = await self.aq.get()
            mark = len(messages)
            messages.append({"role": "user", "content": user})
            self.created = 0
            try:
                await self.turn(client, messages)
            except Exception as e:
                self.say("sys", f"[Error del modelo] {flatten(e)[:300]}")
                del messages[mark:]              # no dejar una llamada a herramienta sin respuesta
            finally:
                trim(messages)
                self.store.chat_busy = False

    async def turn(self, client, messages):
        for _ in range(MAX_STEPS):
            resp = await client.chat(
                model=MODEL, messages=[{"role": "system", "content": self.system()}] + messages,
                tools=TOOLS, options={"num_ctx": NUM_CTX, "temperature": 0})
            msg = resp["message"]
            messages.append(msg)
            text = (attr(msg, "content") or "").strip()
            if text:
                self.say("agent", "Agente: " + text)
            calls = attr(msg, "tool_calls") or []
            if not calls:
                return
            for tc in calls:
                fn = attr(tc, "function")
                name = attr(fn, "name")
                args = attr(fn, "arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                out = await self.run_tool(name, dict(args))
                messages.append({"role": "tool", "tool_name": name, "content": out})
        self.say("sys", "[Se alcanzó el tope de pasos para este mensaje]")

    async def run_tool(self, name, args):
        try:
            if name == "consultar_estado":
                return await self.t_estado()
            if name == "listar_pagos":
                return self.t_listar()
            if name == "programar_pago":
                return await self.t_programar(args, direct=False)
            if name == "pagar_ahora":
                return await self.t_programar(args, direct=True)
            return f"ERROR: herramienta desconocida: {name}"
        except ValueError as e:
            return f"ERROR: {e}"

    async def t_estado(self):
        s = self.store
        s.want_balance = True
        s.wake = True
        await asyncio.sleep(3)                   # da tiempo a refrescar el saldo desde Belo
        return json.dumps({
            "hoy": date.today().isoformat(), "moneda": "COP",
            "presupuesto_mensual": str(s.d["budget"]), "gastado_este_mes": str(s.spent()),
            "reservado": str(s.held()), "restante": str(s.remaining()),
            "saldo_belo": None if s.balance is None else str(s.balance),
            "modo": "simulación" if s.d["dry_run"] else "real"}, ensure_ascii=False)

    def t_listar(self):
        rows = sorted(self.store.snapshot()["payments"], key=lambda p: p["date"])[-30:]
        if not rows:
            return "No hay pagos programados."
        return json.dumps([{"id": p["id"], "nombre": p["name"], "fecha": p["date"], "belotag": p["belotag"],
                            "valor": p["amount"], "estado": STATUS.get(p["status"], p["status"]),
                            "detalle": p.get("note", "")} for p in rows], ensure_ascii=False)

    async def t_programar(self, a, direct):
        s = self.store
        if self.created >= MAX_PAYMENTS_PER_MSG:
            return f"RECHAZADO: máximo {MAX_PAYMENTS_PER_MSG} pagos por cada mensaje del usuario."
        name = str(a.get("nombre") or "").strip()
        tag = str(a.get("belotag") or "").strip()
        if not name:
            raise ValueError("falta el nombre del pago")
        if not tag or " " in tag:
            raise ValueError("belotag ausente o inválido")
        amount = to_amount(a.get("valor"))
        when = date.today() if direct else parse_date(str(a.get("fecha") or ""))
        if when < date.today():
            raise ValueError("la fecha no puede ser anterior a hoy")

        ym = when.strftime("%Y-%m")
        budget = Decimal(s.d["budget"])
        comp = s.month_commitment(ym) + amount
        over = comp > budget
        warn = (f"El mes {ym} quedaría comprometido en {cop(comp)} sobre un presupuesto de {cop(budget)}.")
        if over and not CHAT_ALLOW_OVERRIDE:
            return f"RECHAZADO: {warn} No se creó el pago."

        modo = "SIMULACIÓN (no se enviará dinero)" if s.d["dry_run"] else "REAL (luego lo aprobarás en la app de Belo)"
        lines = [f"El agente quiere {'pagar AHORA' if direct else 'programar un pago'}:", "",
                 f"Nombre: {name}", f"Valor: {cop(amount)} COP", f"Belotag: {tag}",
                 f"Fecha: {when.isoformat()}", f"Modo: {modo}"]
        if over:
            lines += ["", f"⚠️ {warn} Al ejecutarse pedirá tu autorización."]
        lines += ["", "¿Confirmas?"]
        ok = await self.ask_ui(lambda app: app.ask("Confirmar pago del agente", "\n".join(lines)))
        if not ok:
            audit("chat_pago_no_confirmado", nombre=name, valor=str(amount), belotag=tag)
            return "El usuario NO confirmó en pantalla; no se creó el pago. No insistas."

        pid = s.add_payment(name, when.isoformat(), tag, amount, source="chat",
                            force=direct, note="Creado desde el chat")
        self.created += 1
        s.wake = True
        s.log(f"💬 Pago creado desde el chat: '{name}' {cop(amount)} a {tag} para {when.isoformat()}")
        audit("chat_pago_creado", id=pid, nombre=name, valor=str(amount), belotag=tag, fecha=when.isoformat())

        if not (direct or when == date.today()):
            return f"OK: pago programado (id {pid}) para {when.isoformat()}. Se ejecutará ese día si la app está abierta."

        for _ in range(MAX_CHAT_WAIT):
            await asyncio.sleep(1)
            p = s.get(pid)
            if not p or p["status"] in ("pagado", "fallido", "rechazado", "esperando_aprobacion"):
                break
        p = s.get(pid) or {}
        st = p.get("status")
        sim = " (SIMULADO: no se envió dinero)" if s.d["dry_run"] else ""
        if st == "pagado":
            return f"PAGADO: {cop(amount)} a {tag}.{sim}"
        if st == "esperando_aprobacion":
            return "ENVIADO A BELO: el usuario debe aprobar el pago en la app de Belo."
        if st in ("fallido", "rechazado"):
            return f"NO SE PAGÓ: {p.get('note', '')}"
        return f"EN CURSO: estado '{STATUS.get(st, st)}'. Puede revisarse en la pestaña de pagos."


# ---------- interfaz ----------
class AddDialog(tk.Toplevel):
    def __init__(self, parent, store):
        super().__init__(parent)
        parent.dialog_open = True
        self.store = store
        self.title("Agregar pago")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.v = {k: tk.StringVar() for k in ("nombre", "fecha", "belotag", "valor")}
        self.v["fecha"].set(date.today().isoformat())
        rows = [("Nombre del pago", "nombre"), ("Fecha (AAAA-MM-DD o DD/MM/AAAA)", "fecha"),
                ("Belotag del destinatario", "belotag"), ("Valor a pagar (COP)", "valor")]
        for i, (label, key) in enumerate(rows):
            ttk.Label(self, text=label).grid(row=i, column=0, sticky="w", padx=10, pady=6)
            ttk.Entry(self, textvariable=self.v[key], width=34).grid(row=i, column=1, padx=10)
        btns = ttk.Frame(self)
        btns.grid(row=len(rows), column=0, columnspan=2, pady=10)
        ttk.Button(btns, text="Guardar", command=self.save).pack(side="left", padx=6)
        ttk.Button(btns, text="Cancelar", command=self.destroy).pack(side="left", padx=6)

    def destroy(self):
        self.master.dialog_open = False
        super().destroy()

    def save(self):
        try:
            name = self.v["nombre"].get().strip()
            if not name:
                raise ValueError("Escribe un nombre para el pago")
            d = parse_date(self.v["fecha"].get())
            if d < date.today():
                raise ValueError("La fecha no puede ser anterior a hoy")
            tag = self.v["belotag"].get().strip()
            if not tag or " " in tag:
                raise ValueError("Belotag inválido")
            amount = parse_amount(self.v["valor"].get())
        except ValueError as e:
            messagebox.showerror("Revisa los datos", str(e), parent=self)
            return
        when = "HOY (en unos segundos)" if d == date.today() else f"el {d.isoformat()}"
        if not messagebox.askyesno("Confirmar pago programado",
                                   f"Se pagarán {cop(amount)} COP a '{tag}' {when}.\n\n¿Es correcto?", parent=self):
            return
        self.store.add_payment(name, d.isoformat(), tag, amount)
        self.store.wake = True
        self.store.log(f"Pago programado: '{name}' {cop(amount)} a {tag} para {d.isoformat()}")
        self.destroy()


class App(tk.Tk):
    def __init__(self, store, chat):
        super().__init__()
        self.store = store
        self.chat = chat
        self.prompted = set()
        self.dialog_open = False
        self.title("Pagos programados · Belo")
        self.geometry("1040x760")
        self._build()
        self.refresh()
        self.pump()

    def _build(self):
        s = self.store
        top = ttk.LabelFrame(self, text="Presupuesto mensual")
        top.pack(fill="x", padx=10, pady=(10, 5))
        self.budget_var = tk.StringVar(value=f"{Decimal(s.d['budget']):f}")
        ttk.Label(top, text="Presupuesto (COP):").grid(row=0, column=0, padx=6, pady=6)
        ttk.Entry(top, textvariable=self.budget_var, width=16).grid(row=0, column=1)
        ttk.Button(top, text="Guardar", command=self.save_budget).grid(row=0, column=2, padx=6)
        self.lbl_stats = ttk.Label(top, text="")
        self.lbl_stats.grid(row=0, column=3, padx=16)
        self.lbl_balance = ttk.Label(top, text="")
        self.lbl_balance.grid(row=1, column=3, padx=16, sticky="w")
        self.sim_var = tk.BooleanVar(value=s.d["dry_run"])
        ttk.Checkbutton(top, text="Modo simulación (no envía dinero)", variable=self.sim_var,
                        command=self.toggle_sim).grid(row=1, column=0, columnspan=3, sticky="w", padx=6)
        self.lbl_mode = tk.Label(top, font=("Segoe UI", 10, "bold"))
        self.lbl_mode.grid(row=2, column=0, columnspan=4, sticky="w", padx=6, pady=(0, 6))

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=10, pady=(6, 4))
        tab_pay, tab_chat = ttk.Frame(nb), ttk.Frame(nb)
        nb.add(tab_pay, text="Pagos programados")
        nb.add(tab_chat, text="Chat con el agente")

        bar = ttk.Frame(tab_pay)
        bar.pack(fill="x", pady=(6, 0))
        tk.Button(bar, text="+", font=("Segoe UI", 16, "bold"), width=3, command=self.add_payment).pack(side="left")
        ttk.Label(bar, text="Agregar pago").pack(side="left", padx=(6, 20))
        ttk.Button(bar, text="Pagar ahora", command=self.pay_now).pack(side="left", padx=4)
        ttk.Button(bar, text="Abrir aprobación en Belo", command=self.open_approval).pack(side="left", padx=4)
        ttk.Button(bar, text="Eliminar", command=self.delete).pack(side="left", padx=4)
        ttk.Button(bar, text="Actualizar saldo", command=self.request_balance).pack(side="left", padx=4)

        cols = [("nombre", "Nombre", 170, "w"), ("fecha", "Fecha", 90, "center"), ("belotag", "Belotag", 130, "w"),
                ("valor", "Valor", 100, "e"), ("estado", "Estado", 200, "w"), ("detalle", "Detalle", 320, "w")]
        self.tree = ttk.Treeview(tab_pay, columns=[c[0] for c in cols], show="headings", selectmode="browse", height=10)
        for key, title, width, anchor in cols:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor=anchor)
        self.tree.pack(fill="both", expand=True, pady=8)
        for tag, color in {"pagado": "#e6f4ea", "fallido": "#fde7e9", "rechazado": "#eeeeee",
                           "requiere_autorizacion": "#fff4e0", "esperando_aprobacion": "#e3f0fd",
                           "vencido": "#fff4e0"}.items():
            self.tree.tag_configure(tag, background=color)

        self._build_chat(tab_chat)

        self.logw = tk.Text(self, height=6, state="disabled", wrap="word")
        self.logw.pack(fill="x", padx=10, pady=(0, 10))

    def _build_chat(self, parent):
        box = ttk.Frame(parent)
        box.pack(fill="both", expand=True, pady=(6, 0))
        self.chat_text = tk.Text(box, state="disabled", wrap="word", height=12)
        sb = ttk.Scrollbar(box, command=self.chat_text.yview)
        self.chat_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.chat_text.pack(side="left", fill="both", expand=True)
        self.chat_text.tag_configure("user", foreground="#0b5394", font=("Segoe UI", 10, "bold"))
        self.chat_text.tag_configure("agent", foreground="#1a1a1a")
        self.chat_text.tag_configure("sys", foreground="#808080", font=("Segoe UI", 9, "italic"))
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=6)
        self.chat_var = tk.StringVar()
        entry = ttk.Entry(row, textvariable=self.chat_var)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        entry.bind("<Return>", self.send_chat)
        self.btn_send = ttk.Button(row, text="Enviar", command=self.send_chat)
        self.btn_send.pack(side="left")
        self.lbl_chat = ttk.Label(row, text="", width=14)
        self.lbl_chat.pack(side="left", padx=6)

    # -- diálogos --
    def ask(self, title, text):
        self.dialog_open = True
        try:
            return messagebox.askyesno(title, text, parent=self)
        finally:
            self.dialog_open = False

    # -- chat --
    def chat_add(self, who, text):
        self.chat_text.config(state="normal")
        self.chat_text.insert("end", text + "\n\n", who)
        self.chat_text.see("end")
        self.chat_text.config(state="disabled")

    def send_chat(self, _event=None):
        if self.store.chat_busy:
            return
        text = self.chat_var.get().strip()
        if not text:
            return
        self.chat_var.set("")
        self.chat_add("user", "Tú: " + text)
        self.store.chat_busy = True
        self.chat.submit(text)

    def pump(self):
        """Cada 150 ms: mensajes del chat y diálogos que piden los otros hilos."""
        try:
            while True:
                try:
                    who, text = self.store.chatq.get_nowait()
                except queue.Empty:
                    break
                self.chat_add(who, text)
            busy = self.store.chat_busy
            self.lbl_chat.config(text="Pensando…" if busy else "")
            self.btn_send.state(["disabled"] if busy else ["!disabled"])
            if not self.dialog_open:
                try:
                    fn, fut = self.store.uiq.get_nowait()
                except queue.Empty:
                    pass
                else:
                    try:
                        fut.set_result(fn(self))
                    except Exception as e:
                        fut.set_exception(e)
        except Exception as e:
            print("Error en pump:", flatten(e))
        self.after(150, self.pump)

    # -- acciones --
    def save_budget(self):
        try:
            v = parse_amount(self.budget_var.get(), allow_zero=True)
        except ValueError as e:
            messagebox.showerror("Presupuesto inválido", str(e), parent=self)
            return
        self.store.set_budget(v)
        self.store.log(f"Presupuesto mensual definido: {cop(v)}")

    def toggle_sim(self):
        sim = self.sim_var.get()
        if not sim and not messagebox.askyesno(
                "Activar modo real",
                "Los pagos programados se enviarán a Belo con dinero real "
                "(igual tendrás que aprobarlos en la app de Belo).\n\n¿Activar modo real?", parent=self):
            self.sim_var.set(True)
            return
        self.store.set_dry_run(sim)

    def request_balance(self):
        self.store.want_balance = True
        self.store.wake = True

    def add_payment(self):
        AddDialog(self, self.store)

    def selected(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("Selecciona un pago", "Elige un pago de la lista primero.", parent=self)
            return None
        return self.store.get(sel[0])

    def pay_now(self):
        p = self.selected()
        if not p:
            return
        if p["status"] not in RETRYABLE:
            messagebox.showinfo("No disponible", f"Este pago está en estado: {STATUS.get(p['status'])}.", parent=self)
            return
        if messagebox.askyesno("Pagar ahora", f"¿Pagar ahora '{p['name']}' por {cop(p['amount'])} a {p['belotag']}?",
                               parent=self):
            self.store.update(p["id"], status="programado", force=True, attempts=0, note="Pago manual en cola")
            self.store.wake = True

    def open_approval(self):
        p = self.selected()
        if p and p.get("approval_url"):
            webbrowser.open(p["approval_url"])
        elif p:
            messagebox.showinfo("Sin enlace", "Este pago no tiene un enlace de aprobación guardado.\n"
                                "Apruébalo desde la app de Belo.", parent=self)

    def delete(self):
        p = self.selected()
        if not p:
            return
        if p["status"] in LOCKED:
            messagebox.showinfo("No se puede eliminar", "Primero resuelve la aprobación pendiente en Belo.", parent=self)
            return
        if messagebox.askyesno("Eliminar", f"¿Eliminar '{p['name']}' de la lista?", parent=self):
            self.store.delete(p["id"])

    # -- refresco periódico --
    def refresh(self):
        try:
            self._refresh()
        except Exception as e:
            print("Error de refresco:", flatten(e))
        self.after(1000, self.refresh)

    def _refresh(self):
        s = self.store
        snap = s.snapshot()
        self.lbl_stats.config(text=(f"Presupuesto: {cop(snap['budget'])}  ·  Gastado: {cop(s.spent())}  ·  "
                                    f"Reservado: {cop(s.held())}  ·  Restante: {cop(s.remaining())}"))
        self.lbl_balance.config(text="Saldo en Belo: " + (cop(s.balance) if s.balance is not None else "—"))
        if snap["dry_run"]:
            self.lbl_mode.config(text="MODO SIMULACIÓN: no se envía dinero", fg="#0a7d33")
        else:
            self.lbl_mode.config(text="MODO REAL: los pagos se envían a Belo y debes aprobarlos en su app", fg="#b00020")

        existing = set(self.tree.get_children())
        for i, p in enumerate(sorted(snap["payments"], key=lambda x: (x["date"], x["name"]))):
            vals = (p["name"], p["date"], p["belotag"], cop(p["amount"]),
                    STATUS.get(p["status"], p["status"]), p.get("note", ""))
            if p["id"] in existing:
                self.tree.item(p["id"], values=vals, tags=(p["status"],))
                existing.discard(p["id"])
            else:
                self.tree.insert("", i, iid=p["id"], values=vals, tags=(p["status"],))
            self.tree.move(p["id"], "", i)
        for iid in existing:
            self.tree.delete(iid)

        lines = []
        while True:
            try:
                lines.append(s.logq.get_nowait())
            except queue.Empty:
                break
        if lines:
            self.logw.config(state="normal")
            self.logw.insert("end", "\n".join(lines) + "\n")
            self.logw.see("end")
            self.logw.config(state="disabled")

        for p in snap["payments"]:                # autorizaciones pendientes
            key = (p["id"], p.get("need"))
            if p["status"] == "requiere_autorizacion" and key not in self.prompted and not self.dialog_open:
                self.prompted.add(key)
                ok = self.ask(
                    "Autorización requerida",
                    f"El pago '{p['name']}' por {cop(p['need'])} a {p['belotag']} supera el presupuesto restante.\n\n"
                    f"{p.get('note', '')}\n\n¿Autorizas este pago?")
                if ok:
                    s.update(p["id"], status="autorizado", authorized_amount=p["need"], note="Autorizado por ti")
                    s.wake = True
                    audit("gui_override_autorizado", payment=p["name"], costo=p["need"])
                else:
                    s.update(p["id"], status="rechazado", note="No autorizaste el pago")
                    audit("gui_override_rechazado", payment=p["name"], costo=p["need"])
                break


def main():
    store = Store()
    chat = ChatWorker(store)
    Worker(store).start()
    chat.start()
    App(store, chat).mainloop()


if __name__ == "__main__":
    main()