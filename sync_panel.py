import asyncio
import json
import os
import urllib.error
import urllib.request
import asyncpg

PANEL_URL = "https://painel-production-18ec5382.up.railway.app/api/tdh-stock-import"
IMPORT_TOKEN = "ab8b4950d55234ef85601629782ea2efa45e4a24418fa8c99c060310f2dc8f5c"

async def export_stock():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        print("TDH stock sync skipped: DATABASE_URL is not configured.")
        return
    conn = await asyncpg.connect(database_url, timeout=20)
    try:
        categories = [dict(r) for r in await conn.fetch("SELECT id, name FROM categories ORDER BY id")]
        variants = [dict(r) for r in await conn.fetch("SELECT id, code, category_id, product_name, size, color, quantity, cost, price FROM variants ORDER BY id")]
        movements = [dict(r) for r in await conn.fetch("SELECT id, variant_id, kind, quantity, note, created_at FROM movements ORDER BY id")]
        bot_users = [dict(r) for r in await conn.fetch("SELECT chat_id FROM bot_users ORDER BY chat_id")]
        payload = {
            "source": "TDH Estoque",
            "categories": categories,
            "variants": variants,
            "movements": movements,
            "bot_users": bot_users,
        }
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        request = urllib.request.Request(
            PANEL_URL,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + IMPORT_TOKEN,
                "User-Agent": "TDH-Estoque-OneTime-Sync/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                print("TDH stock sync:", response.status, response.read(1000).decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            detail = exc.read(1000).decode("utf-8", "replace")
            if exc.code == 409 and "already_imported" in detail:
                print("TDH stock sync already completed; no changes made.")
            else:
                print("TDH stock sync failed:", exc.code, detail)
    finally:
        await conn.close()

if __name__ == "__main__":
    try:
        asyncio.run(export_stock())
    except Exception as exc:
        print("TDH stock sync failed safely; bot startup will continue:", repr(exc))
