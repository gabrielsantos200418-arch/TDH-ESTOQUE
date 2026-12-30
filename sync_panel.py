import asyncio
import json
import os
import urllib.error
import urllib.request
import time
import asyncpg

PANEL_URL = "https://painel-production-18ec5382.up.railway.app/api/tdh-stock-import"
IMPORT_TOKEN = os.getenv("BOT_TOKEN")

async def export_stock():
    database_url = os.getenv("DATABASE_URL")
    if not database_url or not IMPORT_TOKEN:
        print("TDH stock sync skipped: required Railway variables are not configured.")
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
        for attempt in range(18):
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    print("TDH stock sync:", response.status, response.read(1000).decode("utf-8", "replace"))
                    break
            except urllib.error.HTTPError as exc:
                detail = exc.read(1000).decode("utf-8", "replace")
                if exc.code == 409 and "already_imported" in detail:
                    print("TDH stock sync already completed; no changes made.")
                    break
                if exc.code in (401, 404, 502, 503, 504) and attempt < 17:
                    print("TDH panel is not ready yet; retry", attempt + 1, "of 18.")
                    time.sleep(10)
                    continue
                print("TDH stock sync failed:", exc.code, detail)
                break
            except Exception as exc:
                if attempt < 17:
                    print("TDH panel connection pending; retry", attempt + 1, "of 18:", repr(exc))
                    time.sleep(10)
                    continue
                print("TDH stock sync failed:", repr(exc))
    finally:
        await conn.close()

if __name__ == "__main__":
    try:
        asyncio.run(export_stock())
    except Exception as exc:
        print("TDH stock sync failed safely; bot startup will continue:", repr(exc))
