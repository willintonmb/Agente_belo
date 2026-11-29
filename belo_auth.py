import asyncio, json, webbrowser
from pathlib import Path
from decimal import Decimal
import httpx2
from aiohttp import web
from pydantic import AnyUrl

from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider, TokenStorage
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)

BELO_URL = "https://b2b.belo.app/mcp"
REDIRECT = "http://localhost:3030/callback"
STORE = Path(".belo_oauth.json")   # añádelo a .gitignore


class FileStorage(TokenStorage):
    def _load(self):
        return json.loads(STORE.read_text()) if STORE.exists() else {}

    def _save(self, d):
        STORE.write_text(json.dumps(d))

    async def get_tokens(self):
        t = self._load().get("tokens")
        return OAuthToken(**t) if t else None

    async def set_tokens(self, tokens):
        d = self._load(); d["tokens"] = tokens.model_dump(mode="json"); self._save(d)

    async def get_client_info(self):
        c = self._load().get("client")
        return OAuthClientInformationFull(**c) if c else None

    async def set_client_info(self, info):
        d = self._load(); d["client"] = info.model_dump(mode="json"); self._save(d)


async def redirect_handler(url: str):
    webbrowser.open(url)


async def callback_handler() -> AuthorizationCodeResult:
    fut = asyncio.get_running_loop().create_future()

    async def cb(request):
        q = request.query
        if "error" in q:
            fut.set_exception(RuntimeError(f"Login rechazado: {q['error']} {q.get('error_description', '')}"))
            return web.Response(text="Error en el login. Revisa la terminal.")
        fut.set_result(AuthorizationCodeResult(code=q["code"], state=q.get("state"), iss=q.get("iss")))
        return web.Response(text="Listo, puedes volver a la terminal.")

    app = web.Application()
    app.add_routes([web.get("/callback", cb)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "localhost", 3030).start()
    try:
        return await fut
    finally:
        await runner.cleanup()


oauth = OAuthClientProvider(
    server_url=BELO_URL,
    client_metadata=OAuthClientMetadata(
        client_name="Agente de presupuesto",
        redirect_uris=[AnyUrl(REDIRECT)],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
        scope="offline_access account:read transactions:read contacts:read pix:read pix:write transfers:read transfers:initiate swaps:execute",
    ),
    storage=FileStorage(),
    redirect_handler=redirect_handler,
    callback_handler=callback_handler,
)

async def dump(mcp, name, args=None):
    res = await mcp.call_tool(name, args or {})
    textos = [c.text for c in res.content if getattr(c, "type", "") == "text"]
    Path("fixtures").mkdir(exist_ok=True)
    Path(f"fixtures/{name}.json").write_text("\n".join(textos), encoding="utf-8")
    print(name, "->", (textos[0][:300] if textos else res))
    
SAFE = {
    "belo_get_balances", "belo_list_transactions", "belo_get_transfer_networks",
    "belo_preview_transfer", "belo_preview_swap", "belo_preview_pix_payout",
    "belo_get_pix_payout_price", "belo_list_contacts",
}

async def safe_call(mcp, name, args=None):
    if name not in SAFE:
        raise PermissionError(f"{name} no está permitido en modo exploración")
    res = await mcp.call_tool(name, args or {})
    text = "\n".join(c.text for c in res.content if getattr(c, "type", "") == "text")
    Path("fixtures").mkdir(exist_ok=True)
    Path(f"fixtures/{name}.json").write_text(text, encoding="utf-8")
    print(f"--- {name} ---\n{text[:1500]}\n")
    return text


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except BaseException as e:
        show(e)