import asyncio, logging, os
from decimal import Decimal
import asyncpg
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

logging.basicConfig(level=logging.INFO)
TOKEN=os.getenv("BOT_TOKEN"); DB_URL=os.getenv("DATABASE_URL")
LIMIT=int(os.getenv("LOW_STOCK_LIMIT","2")); pool=None

class P(StatesGroup):
    name=State(); size=State(); color=State(); qty=State(); cost=State(); price=State()
class C(StatesGroup): name=State()
class M(StatesGroup): code=State(); qty=State(); note=State()

def keyboard(items):
    b=InlineKeyboardBuilder()
    for label,data in items: b.button(text=label,callback_data=data)
    b.adjust(1); return b.as_markup()
def menu():
    return keyboard([("➕ Cadastrar produto","product"),("📦 Consultar estoque","stock"),("🔄 Entrada / saída","move"),("🏷️ Categorias","categories"),("📊 Relatórios","reports"),("🧾 Histórico","history")])
def money(x): return ("R$ "+f"{Decimal(x):,.2f}").replace(",","X").replace(".",",").replace("X",".")
def parse_money(x): return Decimal(x.strip().replace("R$","").replace(".","").replace(",",".").strip())
async def db():
    global pool
    if pool is None: pool=await asyncpg.create_pool(DB_URL,min_size=1,max_size=5)
    return pool
async def setup():
    p=await db()
    async with p.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS categories(id BIGSERIAL PRIMARY KEY,name TEXT UNIQUE NOT NULL);
        CREATE TABLE IF NOT EXISTS variants(id BIGSERIAL PRIMARY KEY,code TEXT UNIQUE,category_id BIGINT REFERENCES categories(id),product_name TEXT NOT NULL,size TEXT NOT NULL,color TEXT NOT NULL,quantity INTEGER NOT NULL DEFAULT 0 CHECK(quantity>=0),cost NUMERIC(12,2) NOT NULL DEFAULT 0,price NUMERIC(12,2) NOT NULL DEFAULT 0,UNIQUE(product_name,size,color));
        CREATE TABLE IF NOT EXISTS movements(id BIGSERIAL PRIMARY KEY,variant_id BIGINT REFERENCES variants(id),kind TEXT NOT NULL CHECK(kind IN ('ENTRADA','SAIDA')),quantity INTEGER NOT NULL CHECK(quantity>0),note TEXT,created_at TIMESTAMPTZ DEFAULT NOW());
        CREATE TABLE IF NOT EXISTS bot_users(chat_id BIGINT PRIMARY KEY);
        CREATE SEQUENCE IF NOT EXISTS variant_code_seq;
        CREATE OR REPLACE FUNCTION tdh_code() RETURNS trigger AS $$
        BEGIN IF NEW.code IS NULL OR NEW.code='' THEN NEW.code:='TDH-'||LPAD(nextval('variant_code_seq')::text,6,'0'); END IF; RETURN NEW; END;
        $$ LANGUAGE plpgsql;
        DROP TRIGGER IF EXISTS tdh_code_trigger ON variants;
        CREATE TRIGGER tdh_code_trigger BEFORE INSERT ON variants FOR EACH ROW EXECUTE FUNCTION tdh_code();
        """)
async def alert(bot,r):
    if r["quantity"]>LIMIT:return
    p=await db()
    async with p.acquire() as c: users=await c.fetch("SELECT chat_id FROM bot_users")
    for u in users:
        try: await bot.send_message(u["chat_id"],f"⚠️ Estoque baixo!\n{r['product_name']} | {r['size']} | {r['color']}\nCódigo: {r['code']}\nRestam {r['quantity']} unidade(s).")
        except Exception: logging.exception("Falha no alerta")
async def start(m:Message):
    p=await db()
    async with p.acquire() as c: await c.execute("INSERT INTO bot_users VALUES($1) ON CONFLICT DO NOTHING",m.chat.id)
    await m.answer("👋 Olá! Eu sou o TDH Estoque.\nControle produtos, variações, entradas, saídas e alertas por aqui.",reply_markup=menu())
async def show_stock(t):
    p=await db()
    async with p.acquire() as c: rows=await c.fetch("SELECT v.*,c.name category FROM variants v LEFT JOIN categories c ON c.id=v.category_id ORDER BY product_name,size,color")
    if not rows: await t.answer("Estoque vazio. Cadastre seu primeiro produto.",reply_markup=menu()); return
    out=["📦 ESTOQUE TDH"]
    for r in rows[:40]: out.append(f"\n{r['product_name']} — {r['code']}\n{r['category'] or 'Sem categoria'} | {r['size']} | {r['color']}\nQtd: {r['quantity']} | Custo {money(r['cost'])} | Venda {money(r['price'])}")
    await t.answer("\n".join(out),reply_markup=keyboard([("⬅️ Menu","home")]))
async def show_categories(t):
    p=await db()
    async with p.acquire() as c: rows=await c.fetch("SELECT name FROM categories ORDER BY name")
    await t.answer("🏷️ CATEGORIAS\n"+("\n".join("• "+r["name"] for r in rows) if rows else "Nenhuma categoria cadastrada."),reply_markup=keyboard([("➕ Nova categoria","catadd"),("⬅️ Menu","home")]))
async def show_reports(t):
    p=await db()
    async with p.acquire() as c:
        r=await c.fetchrow("SELECT COUNT(*) n,COALESCE(SUM(quantity),0) units,COALESCE(SUM(quantity*cost),0) invested,COALESCE(SUM(quantity*price),0) potential FROM variants")
        low=await c.fetch("SELECT product_name,size,color,quantity,code FROM variants WHERE quantity<=$1 ORDER BY quantity LIMIT 25",LIMIT)
        zero=await c.fetchval("SELECT COUNT(*) FROM variants WHERE quantity=0")
    out=[f"📊 RELATÓRIO TDH\nVariações: {r['n']}\nUnidades: {r['units']}\nInvestimento: {money(r['invested'])}\nVenda potencial: {money(r['potential'])}\nLucro bruto potencial: {money(r['potential']-r['invested'])}\nSem estoque: {zero}\n\n⚠️ ESTOQUE BAIXO (até {LIMIT})"]
    out += [f"• {x['product_name']} / {x['size']} / {x['color']}: {x['quantity']} ({x['code']})" for x in low]
    if not low:out.append("Nenhuma variação com estoque baixo.")
    await t.answer("\n".join(out),reply_markup=keyboard([("⬅️ Menu","home")]))
async def show_history(t):
    p=await db()
    async with p.acquire() as c: rows=await c.fetch("SELECT m.*,v.product_name,v.code FROM movements m JOIN variants v ON v.id=m.variant_id ORDER BY created_at DESC LIMIT 20")
    out=[f"{x['created_at']:%d/%m %H:%M} | {x['kind']} {x['quantity']} | {x['product_name']} ({x['code']})" for x in rows]
    await t.answer("🧾 HISTÓRICO\n"+("\n".join(out) if out else "Nenhuma movimentação."),reply_markup=keyboard([("⬅️ Menu","home")]))
async def product_begin(q,state):
    await state.clear();p=await db()
    async with p.acquire() as c: cats=await c.fetch("SELECT id,name FROM categories ORDER BY name")
    opts=[(x["name"],f"cat:{x['id']}") for x in cats]+[("Sem categoria","cat:0"),("➕ Criar categoria","catadd"),("Cancelar","home")]
    await q.message.answer("Escolha a categoria:",reply_markup=keyboard(opts));await q.answer()
async def cat_begin(q,state):
    await state.set_state(C.name);await q.message.answer("Digite o nome da categoria:");await q.answer()
async def cat_save(m,state):
    name=m.text.strip()[:60]
    if not name:await m.answer("Digite um nome válido.");return
    p=await db()
    try:
        async with p.acquire() as c:await c.execute("INSERT INTO categories(name) VALUES($1)",name)
    except asyncpg.UniqueViolationError:await m.answer("Categoria já cadastrada. Digite outro nome:");return
    await state.clear();await m.answer("Categoria cadastrada!",reply_markup=menu())
async def p_name(m,state):
    name=m.text.strip()[:100]
    if not name:await m.answer("Digite um nome válido.");return
    await state.update_data(name=name);await state.set_state(P.size);await m.answer("Tamanho (P, M, G, GG ou Único):")
async def p_size(m,state):
    await state.update_data(size=m.text.strip()[:20] or "-");await state.set_state(P.color);await m.answer("Cor (Preto, Branco ou Única):")
async def p_color(m,state):
    await state.update_data(color=m.text.strip()[:30] or "-");await state.set_state(P.qty);await m.answer("Quantidade inicial (inteiro >= 0):")
async def p_qty(m,state):
    try:q=int(m.text.strip());assert q>=0
    except:await m.answer("Digite um número inteiro igual ou maior que zero.");return
    await state.update_data(qty=q);await state.set_state(P.cost);await m.answer("Custo unitário (ex.: 60,00):")
async def p_cost(m,state):
    try:v=parse_money(m.text);assert v>=0
    except:await m.answer("Valor inválido. Exemplo: 60,00");return
    await state.update_data(cost=v);await state.set_state(P.price);await m.answer("Preço de venda (ex.: 89,90):")
async def p_price(m,state):
    try:v=parse_money(m.text);assert v>=0
    except:await m.answer("Valor inválido. Exemplo: 89,90");return
    d=await state.get_data();p=await db()
    try:
        async with p.acquire() as c:
            async with c.transaction():
                r=await c.fetchrow("INSERT INTO variants(category_id,product_name,size,color,quantity,cost,price) VALUES($1,$2,$3,$4,$5,$6,$7) RETURNING *",d.get("category_id"),d["name"],d["size"],d["color"],d["qty"],d["cost"],v)
                if d["qty"]:await c.execute("INSERT INTO movements(variant_id,kind,quantity,note) VALUES($1,'ENTRADA',$2,'Estoque inicial')",r["id"],d["qty"])
    except asyncpg.UniqueViolationError:
        await state.clear();await m.answer("Essa combinação já existe. Use Entrada para atualizar o estoque.",reply_markup=menu());return
    await state.clear();await m.answer(f"Produto cadastrado!\n{r['product_name']} | {r['size']} | {r['color']}\nCódigo: {r['code']}\nQtd: {r['quantity']} | Custo: {money(r['cost'])} | Venda: {money(r['price'])}",reply_markup=menu());await alert(m.bot,r)
async def move_begin(q,state):
    await state.clear();await state.set_state(M.code);await q.message.answer("Informe o código (TDH-000001):");await q.answer()
async def move_code(m,state):
    p=await db()
    async with p.acquire() as c:r=await c.fetchrow("SELECT * FROM variants WHERE code=$1",m.text.strip().upper())
    if not r:await m.answer("Código não encontrado. Tente novamente ou /cancelar.");return
    await state.update_data(variant_id=r["id"],current=r["quantity"])
    await m.answer(f"{r['product_name']} | {r['size']} | {r['color']}\nSaldo: {r['quantity']}",reply_markup=keyboard([("📥 Entrada","kind:ENTRADA"),("📤 Saída","kind:SAIDA")]))
async def move_qty(m,state):
    try:q=int(m.text.strip());assert q>0
    except:await m.answer("Digite um inteiro maior que zero.");return
    d=await state.get_data()
    if d["kind"]=="SAIDA" and q>d["current"]:await m.answer(f"Saldo insuficiente: há {d['current']}. Informe outra quantidade.");return
    await state.update_data(qty=q);await state.set_state(M.note);await m.answer("Observação opcional (digite - para pular):")
async def move_note(m,state):
    d=await state.get_data();note="" if m.text.strip()=="-" else m.text.strip()[:180]
    delta=d["qty"] if d["kind"]=="ENTRADA" else -d["qty"];p=await db()
    async with p.acquire() as c:
        async with c.transaction():
            r=await c.fetchrow("UPDATE variants SET quantity=quantity+$1 WHERE id=$2 AND quantity+$1>=0 RETURNING *",delta,d["variant_id"])
            if r:await c.execute("INSERT INTO movements(variant_id,kind,quantity,note) VALUES($1,$2,$3,$4)",d["variant_id"],d["kind"],d["qty"],note)
    await state.clear()
    if not r:await m.answer("Saldo insuficiente.",reply_markup=menu());return
    await m.answer(f"Movimentação registrada! Novo saldo: {r['quantity']} unidade(s).",reply_markup=menu());await alert(m.bot,r)
async def search(m):
    term=m.text.partition(" ")[2].strip()
    if not term:await m.answer("Use /buscar nome ou código.");return
    p=await db()
    async with p.acquire() as c:rows=await c.fetch("SELECT * FROM variants WHERE code ILIKE $1 OR product_name ILIKE $2 LIMIT 25",f"%{term}%",f"%{term}%")
    await m.answer("\n\n".join(f"{x['product_name']} | {x['size']} | {x['color']}\n{x['code']} — {x['quantity']} un." for x in rows) if rows else "Nenhum produto encontrado.",reply_markup=menu())
async def cancel(m,state):
    await state.clear();await m.answer("Operação cancelada.",reply_markup=menu())
async def callbacks(q,state):
    d=q.data
    if d=="home":await state.clear();await q.message.answer("Menu principal — TDH Estoque",reply_markup=menu());await q.answer()
    elif d=="product":await product_begin(q,state)
    elif d.startswith("cat:"):
        await state.update_data(category_id=int(d.split(":")[1]) or None);await state.set_state(P.name);await q.message.answer("Nome do produto:");await q.answer()
    elif d=="catadd":await cat_begin(q,state)
    elif d=="stock":await show_stock(q.message);await q.answer()
    elif d=="move":await move_begin(q,state)
    elif d.startswith("kind:"):
        await state.update_data(kind=d.split(":")[1]);await state.set_state(M.qty);await q.message.answer("Quantidade:");await q.answer()
    elif d=="categories":await show_categories(q.message);await q.answer()
    elif d=="reports":await show_reports(q.message);await q.answer()
    elif d=="history":await show_history(q.message);await q.answer()
    else:await q.answer()
async def main():
    if not TOKEN:raise RuntimeError("Configure BOT_TOKEN no Railway.")
    if not DB_URL:raise RuntimeError("Configure DATABASE_URL no Railway.")
    await setup()
    bot=Bot(TOKEN,default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
    dp=Dispatcher(storage=MemoryStorage())
    dp.message.register(start,CommandStart());dp.message.register(cancel,Command("cancelar"));dp.message.register(search,Command("buscar"))
    dp.message.register(cat_save,C.name);dp.message.register(p_name,P.name);dp.message.register(p_size,P.size);dp.message.register(p_color,P.color);dp.message.register(p_qty,P.qty);dp.message.register(p_cost,P.cost);dp.message.register(p_price,P.price)
    dp.message.register(move_code,M.code);dp.message.register(move_qty,M.qty);dp.message.register(move_note,M.note);dp.callback_query.register(callbacks)
    logging.info("TDH Estoque iniciado.");await dp.start_polling(bot)
if __name__=="__main__":asyncio.run(main())
