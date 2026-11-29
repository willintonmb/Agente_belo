import asyncio, json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx2
import os
from google import genai
from google.genai import types
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from belo_auth import oauth, BELO_URL

MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
CURRENCY = "COLt"
BUDGET_COP = Decimal("3000")     # presupuesto del demo
DRY_RUN = True                   # True: nunca se envía dinero. Ponlo en False al final.

ALLOWED = {                      # superficie mínima: lo demás ni lo ve el modelo
    "belo_get_balances", "belo_list_transactions", "belo_get_transaction",
    "belo_list_contacts", "belo_get_transfer_networks",
    "belo_preview_transfer", "belo_confirm_transfer",
}
ALLOWED_RAILS = {"BELOTAG"}

STATE, AUDIT = Path("budget_state.json"), Path("audit.jsonl")


def audit(event, **kw):
    row = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **kw}
    with AUDIT.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


class Budget:
    def __init__(self, limit):
        s = json.loads(STATE.read_text()) if STATE.exists() else {}
        self.limit = limit
        self.spent = Decimal(s.get("spent", "0"))
        self.counted = s.get("counted", [])
        self.holds = {k: Decimal(v) for k, v in s.get("holds", {}).items()}
        self.costs = {k: Decimal(v) for k, v in s.get("costs", {}).items()}
        self.previews, self.overrides = {}, set()

    def remaining(self):
        return self.limit - self.spent - sum(self.holds.values(), Decimal(0))

    def save(self):
        STATE.write_text(json.dumps({
            "spent": str(self.spent), "counted": self.counted,
            "holds": {k: str(v) for k, v in self.holds.items()},
            "costs": {k: str(v) for k, v in self.costs.items()},
        }))


def parse(text):
    try:
        d = json.loads(text)
    except (TypeError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    inner = d.get("data")
    return inner if isinstance(inner, dict) else d

def attr(obj, *names, default=None):
    """Lee el primer atributo que exista (camelCase o snake_case, según la versión del SDK)."""
    for n in names:
        if hasattr(obj, n):
            return getattr(obj, n)
    return default

KEEP = {"type", "properties", "required", "description", "enum", "items"}

def clean_schema(s):
    if isinstance(s, dict):
        out = {}
        for k, v in s.items():
            if k == "properties" and isinstance(v, dict):
                out[k] = {n: clean_schema(sub) for n, sub in v.items()}
            elif k in KEEP:
                out[k] = clean_schema(v)
        return out
    if isinstance(s, list):
        return [clean_schema(x) for x in s]
    return s

def to_decl(t):
    schema = clean_schema(attr(t, "inputSchema", "input_schema", default={}))
    kwargs = {"name": t.name, "description": t.description or ""}
    if schema.get("properties"):          # Gemini rechaza objetos sin propiedades
        kwargs["parameters"] = schema
    return types.FunctionDeclaration(**kwargs)

def cost_in_cop(d):
    """Suma de los `debits` del preview (comisión incluida). Si algo no cuadra: None."""
    try:
        debits = d.get("debits") or []
        if not debits:
            return None
        total = Decimal(0)
        for x in debits:
            if (x.get("currency") or x.get("currencyCode")) != CURRENCY:
                return None
            total += Decimal(str(x["amount"]))
        return total
    except (InvalidOperation, KeyError, AttributeError, TypeError):
        return None


def guard(b, name, args):
    """Decide ANTES de llamar a Belo. Devuelve ('allow'|'ask'|'block', motivo)."""
    if name not in ALLOWED:
        return "block", "herramienta no permitida"
    if name == "belo_preview_transfer":
        if args.get("addressType") not in ALLOWED_RAILS:
            return "block", f"solo se permiten pagos por {sorted(ALLOWED_RAILS)}"
        if args.get("currency") != CURRENCY:
            return "block", f"solo se paga en {CURRENCY}"
    if name == "belo_confirm_transfer":
        txid = args.get("transactionId")
        if txid in b.holds or txid in b.counted:
            return "allow", ""        # reintento/espera de una transacción ya contada
        p = b.previews.get(txid)
        if not p or p["tool"] != "belo_preview_transfer":
            return "block", "no hay una cotización de esta sesión para esa transacción"
        if p["cost"] is None:
            return "block", "no pude calcular el costo en COP de la cotización"
        if txid in b.overrides:
            return "allow", ""
        if p["cost"] > b.remaining():
            return "ask", (f"Este pago ({p['cost']} COP) excede el presupuesto restante "
                           f"({b.remaining()} COP) por {p['cost'] - b.remaining()} COP")
    return "allow", ""


async def call_text(mcp, name, args):
    res = await mcp.call_tool(name, args)
    text = "\n".join(c.text for c in res.content if getattr(c, "type", "") == "text")
    return ("ERROR: " + text) if attr(res, "isError", "is_error", default=False) else text


def register_preview(b, name, text):
    d = parse(text)
    txid = d.get("id")
    if not txid:
        return "[SISTEMA: no encontré el id de la cotización]"
    cost = cost_in_cop(d)
    b.previews[txid] = {"tool": name, "cost": cost}
    if cost is None:
        return "[SISTEMA: no pude calcular el costo en COP; el confirm será bloqueado]"
    b.costs[txid] = cost
    b.save()
    return f"[SISTEMA: costo para el presupuesto {cost} COP; restante {b.remaining()} COP]"


async def settle(mcp, b, txid):
    """La verdad la dice el ledger: solo cuenta lo que Belo reporta como pending/success."""
    cost = b.costs.get(txid)
    if cost is None:
        return None
    d = parse(await call_text(mcp, "belo_get_transaction", {"transactionId": txid}))
    status = d.get("status")
    if status in ("pending", "success"):
        b.holds.pop(txid, None)
        if txid not in b.counted:
            b.counted.append(txid)
            b.spent += cost
    elif status == "awaiting_approval":
        b.holds[txid] = cost          # reservado: evita comprometer el mismo presupuesto dos veces
    elif status == "failed":
        b.holds.pop(txid, None)
        if txid in b.counted:
            b.counted.remove(txid)
            b.spent -= cost
    b.save()
    audit("estado", txid=txid, status=status, costo=cost, restante=b.remaining())
    return status


async def execute(mcp, b, name, args):
    decision, why = guard(b, name, args)
    if decision == "ask":
        print(f"\n⚠️  {why}.")
        if input("¿Autorizas el override? (s/n): ").strip().lower() == "s":
            b.overrides.add(args["transactionId"])
            decision = "allow"
            audit("override_aprobado", args=args, motivo=why)
        else:
            decision, why = "block", why + " (el usuario rechazó el override)"
    if decision == "block":
        audit("bloqueado", tool=name, args=args, motivo=why)
        return f"BLOQUEADO: {why}. No intentes eludir esta regla."

    if DRY_RUN and name == "belo_confirm_transfer":
        txid = args["transactionId"]
        if txid not in b.counted:
            b.counted.append(txid)
            b.spent += b.costs[txid]
            b.save()
        audit("simulado", tool=name, args=args, restante=b.remaining())
        return f"SIMULADO (DRY_RUN): no se envió dinero. Restante: {b.remaining()} COP"

    try:
        text = await call_text(mcp, name, args)
    except Exception as e:
        text = f"ERROR: {e}"
    audit("llamada", tool=name, args=args, resultado=text[:3000])
    if text.startswith("ERROR"):
        return text
    if name == "belo_preview_transfer":
        text += "\n" + register_preview(b, name, text)
    if name == "belo_confirm_transfer":
        status = await settle(mcp, b, args["transactionId"])
        text += f"\n[SISTEMA: estado verificado en el ledger: {status}]"
    return text


SYSTEM = """Eres un agente de pagos con presupuesto. Moneda: pesos colombianos (COLt). Español, breve.
Para pagar: (1) belo_get_transfer_networks si dudas de la red, (2) belo_preview_transfer,
(3) muestra destinatario, monto, comisión, lo que se descuenta del balance y cuánto presupuesto queda,
(4) solo si el usuario dice explícitamente que sí a ESA cotización, llama a belo_confirm_transfer.
Nunca inventes montos ni destinatarios. Si una herramienta responde BLOQUEADO, explica el motivo al usuario
y no intentes eludirlo (ni partiendo el pago ni con otra herramienta).
Si el estado es awaiting_approval, avisa que debe aprobar en la app de Belo y vuelve a llamar a
belo_confirm_transfer con el mismo transactionId y waitForApproval=true."""


def make_config(b, decls):
    system = SYSTEM + (f"\nPresupuesto: límite {b.limit}, gastado {b.spent}, "
                       f"restante {b.remaining()} COP.")
    return types.GenerateContentConfig(
        system_instruction=system,
        tools=[types.Tool(function_declarations=decls)],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )


async def chat(mcp, decls):
    client, b = genai.Client(), Budget(BUDGET_COP)
    for txid in list(b.holds):
        await settle(mcp, b, txid)
    contents = []
    print(f"Presupuesto: {b.limit} COP | restante: {b.remaining()} | DRY_RUN={DRY_RUN} | modelo={MODEL}")
    while True:
        user = input("\nTú: ").strip()
        if user.lower() in {"salir", "exit"}:
            break
        mark = len(contents)
        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=user)]))
        while True:
            try:
                resp = await asyncio.to_thread(
                    client.models.generate_content, model=MODEL,
                    contents=contents, config=make_config(b, decls))
            except Exception as e:
                print(f"\n[Error del modelo] {e}")
                del contents[mark:]          # evita dejar una llamada a herramienta sin respuesta
                break
            if not resp.candidates or not resp.candidates[0].content:
                print("\nAgente: (el modelo no devolvió contenido)")
                del contents[mark:]
                break
            content = resp.candidates[0].content
            contents.append(content)         # se guarda tal cual: conserva firmas internas del modelo
            parts = content.parts or []
            texts = [p.text for p in parts if p.text]
            if texts:
                print("\nAgente:", "\n".join(texts))
            calls = [p.function_call for p in parts if p.function_call]
            if not calls:
                break
            results = []
            for c in calls:
                out = await execute(mcp, b, c.name, dict(c.args or {}))
                results.append(types.Part.from_function_response(
                    name=c.name, response={"result": out}))
            contents.append(types.Content(role="user", parts=results))
    client, b = Anthropic(), Budget(BUDGET_COP)
    for txid in list(b.holds):
        await settle(mcp, b, txid)           # reconcilia pagos que quedaron esperando aprobación
    messages = []
    print(f"Presupuesto: {b.limit} COP | restante: {b.remaining()} | DRY_RUN={DRY_RUN}")
    while True:
        user = input("\nTú: ").strip()
        if user.lower() in {"salir", "exit"}:
            break
        messages.append({"role": "user", "content": user})
        while True:
            system = SYSTEM + (f"\nPresupuesto: límite {b.limit}, gastado {b.spent}, "
                               f"restante {b.remaining()} COP.")
            resp = await asyncio.to_thread(
                client.messages.create, model=MODEL, max_tokens=1500,
                system=system, tools=anth_tools, messages=messages)
            messages.append({"role": "assistant", "content": resp.content})
            texts = [x.text for x in resp.content if x.type == "text"]
            if texts:
                print("\nAgente:", "\n".join(texts))
            uses = [x for x in resp.content if x.type == "tool_use"]
            if not uses:
                break
            results = []
            for u in uses:
                out = await execute(mcp, b, u.name, u.input)
                results.append({"type": "tool_result", "tool_use_id": u.id, "content": out})
            messages.append({"role": "user", "content": results})


async def main():
    async with httpx2.AsyncClient(auth=oauth, follow_redirects=True,
                                  timeout=httpx2.Timeout(30.0, read=600.0)) as http:
        async with streamable_http_client(BELO_URL, http_client=http) as streams:
            async with ClientSession(*streams) as mcp:
                await mcp.initialize()
                tools = [t for t in (await mcp.list_tools()).tools if t.name in ALLOWED]
                decls = [to_decl(t) for t in tools]
                await chat(mcp, decls)


def show(exc, depth=0):
    if isinstance(exc, BaseExceptionGroup):
        for e in exc.exceptions:
            show(e, depth + 1)
    else:
        print("  " * depth + f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except BaseException as e:
        show(e)