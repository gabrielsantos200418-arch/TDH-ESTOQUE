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
from aiogram.exceptions import TelegramNetworkError
from PIL import Image, ImageOps, ImageEnhance, ImageFilter
import pytesseract
import io, re, unicodedata
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sync_panel import export_stock

logging.basicConfig(level=logging.INFO)
TOKEN=os.getenv("BOT_TOKEN"); DB_URL=os.getenv("DATABASE_URL")
LIMIT=int(os.getenv("LOW_STOCK_LIMIT","2")); pool=None

class P(StatesGroup):
    name=State(); size=State(); color=State(); qty=State(); cost=State(); price=State()
class C(StatesGroup): name=State()
class B(StatesGroup): category=State(); text=State(); category_decision=State(); price_cost=State(); price_sale=State(); preview=State()
class M(StatesGroup): code=State(); qty=State(); note=State()
class Q(StatesGroup): name=State(); color=State(); size=State(); qty=State(); cost=State(); price=State(); preview=State()
class E(StatesGroup):
    search=State(); value=State(); category_name=State()

def keyboard(items):
    b=InlineKeyboardBuilder()
    for label,data in items: b.button(text=label,callback_data=data)
    b.adjust(1); return b.as_markup()
def menu():
    return keyboard([("➕ Cadastrar produto","product"),("⚡ Nova variação de produto","quick"),("🧠 Cadastro em lote (texto)","batch"),("📷 Cadastro por foto","photohelp"),("📦 Consultar estoque","stock"),("🔄 Entrada / saída","move"),("🏷️ Categorias","categories"),("🗂️ Organizar produtos","orgbegin"),("✏️ Editar produto","editbegin"),("📝 Editar categoria","editcatbegin"),("📊 Relatórios","reports"),("🧾 Histórico","history")])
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


def norm(s):
    s=unicodedata.normalize("NFKD",s.lower())
    return "".join(ch for ch in s if not unicodedata.combining(ch)).strip()

def split_values(s):
    return [x.strip() for x in re.split(r"[,;/]|\be\b",s,flags=re.I) if x.strip()]

def parse_rows_batch(raw):
    """Aceita uma variação por linha: Produto - Cor - Tamanho - Qtd - Custo - Venda."""
    lines=[re.sub(r"^[•*\-\s]+","",x).strip() for x in raw.replace("\r","").splitlines()]
    lines=[x for x in lines if x]
    if not lines:
        return None

    # Também aceita um título isolado seguido por: Cor - Tamanho - Qtd - Custo - Venda.
    default_name=None
    if len(lines)>1 and len(re.split(r"\s+[-–—|]\s+",lines[0]))==1:
        default_name=lines[0]
        lines=lines[1:]

    products=[]
    for line in lines:
        parts=[x.strip() for x in re.split(r"\s+[-–—|]\s+",line)]
        if len(parts)==6:
            name,color,size,qty,cost,price=parts
        elif len(parts)==5 and default_name:
            color,size,qty,cost,price=parts
            name=default_name
        else:
            return None
        try:
            quantity=int(re.sub(r"[^0-9]","",qty))
            unit_cost=parse_money(cost)
            sale_price=parse_money(price)
            if quantity<0 or unit_cost<0 or sale_price<0:
                raise ValueError()
        except Exception:
            raise ValueError(f"Não consegui interpretar a quantidade ou os preços desta linha: {line}")
        if not name or not color or not size:
            raise ValueError(f"Faltou nome, cor ou tamanho nesta linha: {line}")
        products.append({
            "name":name.strip(),
            "category":None,
            "size":size.strip().upper(),
            "color":color.strip(),
            "qty":quantity,
            "cost":str(unit_cost),
            "price":str(sale_price)
        })
    if products:
        if len(products)>100:
            raise ValueError("O limite é de 100 variações por cadastro.")
        return products
    return None


def parse_flexible_rows(raw):
    """Extrai variações mesmo com rótulos, separadores e espaços diferentes."""
    lines = [re.sub(r"^[•*>\-\s]+", "", x.replace("\u00a0", " ").strip()) for x in raw.splitlines()]
    lines = [re.sub(r"\s+", " ", x).strip() for x in lines if x.strip()]
    if not lines:
        return None

    # Linhas com dois valores monetários: identifica os valores sem depender
    # de R$, ponto, vírgula ou espaços específicos.
    money_re = re.compile(r"(?:R\s*\$\s*)?-?\d+(?:[.,]\d{1,2})")
    size_re = re.compile(r"^(?:PP|P|M|G|GG|XG|XGG|XXG|EG|U|ÚNICO|UNICO|36|38|40|42|44|46|48|50|52)$", re.I)
    output = []
    default_name = None

    # Título sozinho pode servir de nome padrão para as linhas seguintes.
    if len(lines) > 1 and not money_re.search(lines[0]) and not re.search(r"\b(?:tamanho|cor|qtd|quantidade|custo|venda)\b", lines[0], re.I):
        default_name = lines[0]

    for original in lines:
        line = original
        if line == default_name:
            continue

        # Primeiro tenta formato separado por hífen, travessão, barra vertical,
        # ponto e vírgula ou tabulação. Hífens internos (Verde-musgo) são preservados.
        parts = [p.strip(" :\t") for p in re.split(r"\s+(?:[-–—|;]|\t)\s*", line) if p.strip()]
        name = color = size = qty = cost = price = None

        # Rótulos explícitos podem aparecer em qualquer ordem.
        labeled = {}
        for key, value in re.findall(r"\b(produto|nome|cor|tamanho|tam|qtd|quantidade|custo|preço de custo|preco de custo|venda|preço|preco)\s*[:=]\s*([^,;|]+)", line, re.I):
            k = norm(key)
            if k in ("produto", "nome"): labeled["name"] = value.strip()
            elif k == "cor": labeled["color"] = value.strip()
            elif k in ("tamanho", "tam"): labeled["size"] = value.strip()
            elif k in ("qtd", "quantidade"): labeled["qty"] = value.strip()
            elif "custo" in k: labeled["cost"] = value.strip()
            elif k in ("venda", "preco", "preco"): labeled["price"] = value.strip()

        if labeled:
            name = labeled.get("name", default_name)
            color = labeled.get("color")
            size = labeled.get("size")
            qty = labeled.get("qty")
            cost = labeled.get("cost")
            price = labeled.get("price")

        if not (name and color and size and qty is not None and cost and price):
            # Extrai os dois preços mais prováveis no fim da linha.
            money_matches = list(money_re.finditer(line))
            if len(money_matches) >= 2:
                cost_match, price_match = money_matches[-2], money_matches[-1]
                cost, price = cost_match.group(), price_match.group()
                left = line[:cost_match.start()] + " " + line[price_match.end():]
                # A quantidade é o inteiro isolado mais próximo dos dados.
                qty_matches = list(re.finditer(r"(?<![\w])\d+(?![\w])", left))
                if qty_matches:
                    qmatch = qty_matches[-1]
                    qty = qmatch.group()
                    left = left[:qmatch.start()] + " " + left[qmatch.end():]
                # O tamanho é reconhecido por tokens comuns de vestuário.
                tokens = list(re.finditer(r"(?<!\w)(PP|P|M|G|GG|XG|XGG|XXG|EG|Único|Unico|U|3[6-9]|4[0-9]|5[0-2])(?!\w)", left, re.I))
                if tokens:
                    sm = tokens[-1]
                    size = sm.group().upper()
                    left = left[:sm.start()] + " " + left[sm.end():]
                # Limpa conectores e separadores; o texto restante contém produto/cor.
                left = re.sub(r"\b(?:produto|nome|cor|tamanho|tam|qtd|quantidade|custo|venda|preço|preco)\b", " ", left, flags=re.I)
                left = re.sub(r"[:=|;,]+", " ", left)
                left = re.sub(r"\s+", " ", left).strip(" -–—")
                words = [w for w in re.split(r"\s+-\s+|\s+–\s+|\s+—\s+|\s{2,}", left) if w.strip()]
                if len(words) >= 2:
                    name, color = words[0].strip(), " ".join(words[1:]).strip()
                elif default_name and left:
                    name, color = default_name, left
                elif len(parts) >= 2 and left:
                    name, color = parts[0], parts[1]
                elif left:
                    name = left
                    color = labeled.get("color")

        try:
            if not (name and color and size and qty is not None and cost and price):
                return None
            quantity = int(re.sub(r"\D", "", str(qty)))
            unit_cost, sale_price = parse_money(str(cost)), parse_money(str(price))
            if quantity < 0 or unit_cost < 0 or sale_price < 0:
                return None
        except Exception:
            return None

        output.append({"name": str(name).strip(), "category": None, "size": str(size).strip().upper(),
                       "color": str(color).strip(), "qty": quantity, "cost": str(unit_cost), "price": str(sale_price)})

    if output and len(output) <= 100:
        return output
    return None



def parse_loose_batch(raw, default_category=None):
    """Interpreta listas simples em blocos, inclusive quantidade=tamanho."""
    blocks=[b.strip() for b in re.split(r"\n\s*\n+",raw.replace("\r","")) if b.strip()]
    if not blocks: return None
    output=[]
    size_pattern=r"PP|P|M|G|GG|XG|XGG|XXG|EG|U|ÚNICO|UNICO|3[6-9]|4[0-9]|5[0-2]"
    money_pattern=re.compile(r"(?<!\w)(?:R\s*\$\s*)?\d+(?:[.,]\d{1,2})(?!\w)",re.I)
    for block in blocks:
        lines=[re.sub(r"^[•*>-]\s*","",x.replace("\u00a0"," ").strip()) for x in block.splitlines() if x.strip()]
        fields={}; descriptive=[]; prices=[]; quantities=[]
        for line in lines:
            m=re.match(r"^(categoria|produto|nome|cor|cores|tamanho|tamanhos|qtd|quantidade|custo|preço de custo|preco de custo|venda|preço de venda|preco de venda)\s*[:=]\s*(.+)$",line,re.I)
            if m:
                key=norm(m.group(1)); val=m.group(2).strip()
                if key in ("produto","nome"): fields["name"]=val
                elif key=="categoria": fields["category"]=val
                elif key in ("cor","cores"): fields["color"]=val
                elif "custo" in key: fields["cost"]=val
                elif key in ("venda","preco de venda"): fields["price"]=val
                continue
            pairs=re.findall(rf"(?<!\w)(\d+)\s*=\s*({size_pattern})(?!\w)|(?<!\w)({size_pattern})\s*=\s*(\d+)(?!\w)",line,re.I)
            if pairs:
                for a,b,c,d in pairs:
                    if a: quantities.append((b.upper(),int(a)))
                    else: quantities.append((c.upper(),int(d)))
                continue
            found=money_pattern.findall(line)
            if found:
                if len(found)>=2: prices.extend(found[-2:])
                elif re.search(r"\b(custo|venda|preço|preco)\b",line,re.I):
                    label=norm(line.split(":",1)[0].split("=",1)[0])
                    if "custo" in label: fields["cost"]=found[0]
                    else: fields["price"]=found[0]
                else: prices.append(found[0])
                continue
            descriptive.append(line.strip(" :;,-"))
        if "name" not in fields and descriptive: fields["name"]=descriptive.pop(0)
        if "category" not in fields and len(descriptive)>=3: fields["category"]=descriptive.pop(0)
        if "color" not in fields and descriptive: fields["color"]=" ".join(descriptive)
        if "category" not in fields: fields["category"]=default_category
        if "cost" not in fields and prices: fields["cost"]=prices.pop(0)
        if "price" not in fields and prices: fields["price"]=prices.pop(0)
        if not fields.get("name") or not fields.get("color"): return None
        if not quantities:
            for line in lines:
                for z,q in re.findall(rf"(?<!\w)({size_pattern})\s*[:=]\s*(\d+)(?!\w)",line,re.I):
                    quantities.append((z.upper(),int(q)))
        if not quantities: return None
        try:
            cost=parse_money(str(fields["cost"])) if fields.get("cost") else None
            price=parse_money(str(fields["price"])) if fields.get("price") else None
            if cost is not None and cost<0: raise ValueError()
            if price is not None and price<0: raise ValueError()
        except Exception: raise ValueError(f"Preço inválido no produto {fields['name']}.")
        for size,qty in quantities:
            if qty<0: raise ValueError("A quantidade não pode ser negativa.")
            output.append({"name":fields["name"].strip(),"category":(fields.get("category") or None),"size":size.upper(),"color":fields["color"].strip(),"qty":qty,"cost":str(cost) if cost is not None else None,"price":str(price) if price is not None else None})
    if output:
        if len(output)>100: raise ValueError("O limite é de 100 variações por cadastro.")
        return output
    return None

def parse_arrow_batch(raw, default_category=None):
    """Interpreta listas de foto/OCR com título do produto e linhas de cor, tamanho e quantidade em ordens variadas."""
    raw=raw.replace("\r","").replace("\u00a0"," ")
    lines=[re.sub(r"^[•*▪>-]\s*","",x.strip()) for x in raw.splitlines() if x.strip()]
    size_pattern=r"PP|P|M|G|GG|XG|XGG|XXG|EG|U|ÚNICO|UNICO|3[6-9]|4[0-9]|5[0-2]"
    size_re=re.compile(rf"(?<!\w)({size_pattern})(?!\w)",re.I)
    output=[]; current_name=None; current_category=default_category
    arrow_re=re.compile(r"^(.+?)\s*(?:→|➜|➝|➔|⟶|⇒|->|-->|—>|–>|−>|»|›|>)\s*(.+)$",re.I)
    for original in lines:
        line=re.sub(r"\s+"," ",original).strip()
        label=re.match(r"^(?:produto|nome)\s*[:=]\s*(.+)$",line,re.I)
        category=re.match(r"^categoria\s*[:=]\s*(.+)$",line,re.I)
        if label:
            current_name=label.group(1).strip(); continue
        if category:
            current_category=category.group(1).strip(); continue
        match=arrow_re.match(line)
        color=None; right=None
        if match:
            color=match.group(1).strip(" :;=-")
            right=match.group(2).strip()
        else:
            # OCR frequentemente perde a seta: "Preto 1 GG" ou "Branco GG 1".
            m=re.match(rf"^(.+?)\s+(\d+)\s+({size_pattern})$",line,re.I)
            if m:
                color=m.group(1).strip(" :;=-"); right=f"{m.group(2)} {m.group(3)}"
            else:
                m=re.match(rf"^(.+?)\s+({size_pattern})\s+(\d+)$",line,re.I)
                if m:
                    color=m.group(1).strip(" :;=-"); right=f"{m.group(2)} {m.group(3)}"
        if color and right:
            if not current_name: return None
            sizes=list(size_re.finditer(right))
            nums=list(re.finditer(r"(?<!\w)\d+(?!\w)",right))
            qty_match=next((n for n in nums if not any(n.start()>=z.start() and n.end()<=z.end() for z in sizes)),None)
            if not sizes or not qty_match:
                # Não aborta o restante: permite que o fluxo de validação explique o dado faltante.
                return None
            output.append({"name":current_name,"category":current_category,"size":sizes[-1].group().upper(),
                           "color":color,"qty":int(qty_match.group()),"cost":None,"price":None})
            continue
        # Linhas de preço não são títulos de produto.
        if re.match(r"^(?:custo|preço|preco|venda)\b",line,re.I) or re.fullmatch(r"(?:R\s*\$\s*)?\d+[,.]\d{1,2}",line,re.I):
            continue
        # Um cabeçalho novo começa o próximo produto.
        current_name=line.strip(" :;=-")
        current_category=default_category
    if output and len(output)<=100:
        return output
    return None

def infer_category_name(product_name):
    """Inferência conservadora pela família do produto."""
    name=norm(product_name)
    rules=[
        (("short","shorts"),"Shorts"),
        (("bermuda","bermudas"),"Bermudas"),
        (("camisa polo","polo"),"Camisas Polo"),
        (("camisa","camiseta","camisetas","camisas"),"Camisetas e camisas"),
        (("calça","calca","calças","calcas"),"Calças"),
        (("jaqueta","casaco","moletom"),"Casacos e jaquetas"),
        (("meia","meias"),"Meias"),
        (("cueca","cuecas"),"Cuecas"),
    ]
    for terms,category in rules:
        if any(re.search(rf"\b{re.escape(norm(term))}\b",name) for term in terms):
            return category
    return None



def parse_photo_flexible(raw, default_category=None):
    """Fallback tolerante para OCR: produto, cor em linha própria e tamanho/quantidade em outra."""
    raw=raw.replace("\r","").replace("\u00a0"," ")
    lines=[re.sub(r"^[•*▪>-]\s*","",x.strip()) for x in raw.splitlines() if x.strip()]
    size=r"PP|P|M|G|GG|XG|XGG|XXG|EG|U|ÚNICO|UNICO|3[6-9]|4[0-9]|5[0-2]"
    size_re=re.compile(rf"(?<!\w)({size})(?!\w)",re.I)
    money_re=re.compile(r"^(?:R\s*\$\s*)?\d+[,.]\d{1,2}$",re.I)
    items=[]; product=None; category=default_category; color=None
    def add_variant(col, spec):
        nonlocal items
        sm=list(size_re.finditer(spec))
        nums=list(re.finditer(r"(?<!\w)\d+(?!\w)",spec))
        qty=next((n for n in nums if not any(n.start()>=z.start() and n.end()<=z.end() for z in sm)),None)
        if sm and qty and product and col:
            items.append({"name":product,"category":category,"size":sm[-1].group().upper(),
                          "color":col.strip(" :;=-"),"qty":int(qty.group()),"cost":None,"price":None})
            return True
        return False
    for line in lines:
        line=re.sub(r"\s+"," ",line).strip()
        m=re.match(r"^(?:produto|nome)\s*[:=]\s*(.+)$",line,re.I)
        if m: product=m.group(1).strip(); color=None; continue
        m=re.match(r"^categoria\s*[:=]\s*(.+)$",line,re.I)
        if m: category=m.group(1).strip(); continue
        if money_re.fullmatch(line) or re.match(r"^(?:custo|venda|preço|preco)\b",line,re.I):
            continue
        # Cor e variação na mesma linha: "Preto: 1 GG", "Preto - GG 1".
        m=re.match(rf"^(.+?)\s*[:\-–—]\s*(.+)$",line)
        if m and add_variant(m.group(1),m.group(2)): continue
        m=re.match(rf"^(.+?)\s+(?:→|➜|->|—>|>)\s*(.+)$",line)
        if m and add_variant(m.group(1),m.group(2)): continue
        if color and add_variant(color,line): continue
        m=re.match(rf"^(.+?)\s+(\d+)\s+({size})$",line,re.I)
        if m and add_variant(m.group(1),f"{m.group(2)} {m.group(3)}"): continue
        m=re.match(rf"^(.+?)\s+({size})\s+(\d+)$",line,re.I)
        if m and add_variant(m.group(1),f"{m.group(2)} {m.group(3)}"): continue
        if re.fullmatch(rf"(?:\d+\s*=\s*{size}|{size}\s*=\s*\d+|\d+\s+{size}|{size}\s+\d+)",line,re.I) and color:
            if add_variant(color,line): continue
        # Linha só com tamanho/quantidade pode vir após a cor.
        if re.fullmatch(rf"(?:\d+\s*=\s*{size}|{size}\s*=\s*\d+|\d+\s+{size}|{size}\s+\d+)",line,re.I):
            continue
        # Sem tamanho/quantidade: primeiro nomeia produto; depois identifica cor.
        if not product:
            product=line.strip(" :;=-")
        elif not size_re.search(line):
            color=line.strip(" :;=-")
        else:
            # Linha mal reconhecida não descarta as variações já extraídas.
            continue
    if items and len(items)<=100: return items
    return None


def parse_compact_size_batch(raw, default_category=None):
    """Reconhece várias combinações quantidade+tamanho na mesma frase, inclusive números por extenso."""
    text_value=raw.replace("\r","\n").replace("\u00a0"," ")
    size=r"PP|P|M|G|GG|XG|XGG|XXG|EG|U|ÚNICO|UNICO|3[6-9]|4[0-9]|5[0-2]"
    quantity=r"\d+|um|uma|uns|umas|dois|duas|tres|quatro|cinco|seis|sete|oito|nove|dez|onze|doze"
    number_words={"um":1,"uma":1,"uns":1,"umas":1,"dois":2,"duas":2,"tres":3,"quatro":4,"cinco":5,"seis":6,"sete":7,"oito":8,"nove":9,"dez":10,"onze":11,"doze":12}
    pair_re=re.compile(rf"(?<!\w)(?:(?P<qty>{quantity})\s*(?:unidades?\s*(?:de\s*)?)?(?P<size>{size})|(?P<size2>{size})\s*(?:=|:|x|×|-)?\s*(?P<qty2>{quantity}))(?!\w)",re.I)
    # Vocabulário amplo de cores em português: nomes simples, tons comerciais e cores compostas.
    color_names=[
        "azul petróleo","azul petroleo","azul marinho","azul royal","azul bic","azul bebê","azul bebe","azul claro","azul escuro","azul celeste","azul turquesa","azul piscina","azul serenity","azul jeans","azul aço","azul acinzentado","azul cobalto","azul índigo","azul indigo",
        "verde musgo","verde oliva","verde militar","verde bandeira","verde limão","verde limao","verde água","verde agua","verde menta","verde esmeralda","verde pistache","verde neon","verde petróleo","verde petroleo","verde floresta","verde claro","verde escuro","verde sage","verde sálvia","verde salvia",
        "vermelho bordô","vermelho bordo","vermelho cereja","vermelho escuro","vermelho vivo","vermelho tomate","vermelho sangue","vermelho queimado",
        "rosa bebê","rosa bebe","rosa pink","rosa choque","rosa antigo","rosa claro","rosa escuro","rosa millennial","rosa chiclete","rosa nude","rosa seco",
        "roxo escuro","roxo claro","roxo uva","roxo berinjela","roxo ametista","lilás claro","lilas claro","lilás","lilas","violeta","lavanda","magenta","fúcsia","fucsia",
        "cinza chumbo","cinza claro","cinza escuro","cinza médio","cinza medio","cinza gelo","cinza prata","cinza grafite","cinza mescla","cinza azulado","cinza quente","cinza frio",
        "marrom café","marrom cafe","marrom chocolate","marrom terra","marrom claro","marrom escuro","marrom acinzentado",
        "off white","off-white","offwhite","branco gelo","branco óptico","branco optico","branco pérola","branco perola","branco neve","branco natural",
        "bege claro","bege escuro","bege areia","bege rosado","bege acinzentado","areia","palha","champanhe","champagne","pérola","perola","marfim","baunilha","creme",
        "vinho","bordô","bordo","marsala","burgundy","ameixa","uva",
        "mostarda","ocre","terracota","telha","tijolo","cobre","bronze","caramelo","camel","conhaque","canela","chocolate",
        "nude","nude rosado","rose","rosé","coral","salmão","salmao","pêssego","pessego","damasco",
        "amarelo claro","amarelo ouro","amarelo neon","amarelo pastel","amarelo queimado","dourado","ouro",
        "laranja neon","laranja queimado","laranja","abóbora","abobora",
        "preto","preta","pretos","pretas","branco","branca","brancos","brancas","azul","vermelho","vermelha","vermelhos","vermelhas","verde","bege","cinza","cinz[aá]","marrom","rosa","roxo","roxa","creme","amarelo","amarela","lil[aá]s","grafite","jeans","marinho","caqui","khaki","mostarda","caramelo","terracota","prata","prateado","prateada","cobre","bronze","transparente","colorido","colorida","mesclado","mesclada","multicolorido","multicolorida"
    ]
    color_words="|".join(sorted(set(color_names),key=len,reverse=True))
    outputs=[]
    for line in [re.sub(r"\s+"," ",x).strip(" ,;") for x in text_value.splitlines() if x.strip()]:
        pairs=list(pair_re.finditer(norm(line)))
        if not pairs:
            continue
        # Recalcula os pares sobre o texto original para preservar o nome e a cor.
        original_pairs=list(pair_re.finditer(line))
        if not original_pairs:
            continue
        spans=[]; quantities=[]
        for match in original_pairs:
            size_value=(match.group("size") or match.group("size2")).upper()
            qty_value=match.group("qty") or match.group("qty2")
            qty_value=norm(qty_value)
            qty=int(qty_value) if qty_value.isdigit() else number_words.get(qty_value)
            if qty is None:
                quantities=[]; break
            quantities.append((size_value,qty))
            spans.append(match.span())
        if not quantities:
            continue
        remainder=line
        for start,end in reversed(spans):
            remainder=remainder[:start]+" "+remainder[end:]
        color_matches=list(re.finditer(rf"(?<!\w)({color_words})(?!\w)",remainder,re.I))
        if not color_matches:
            continue
        color_match=color_matches[-1]
        color=color_match.group(1).strip()
        color_alias={"preta":"Preto","pretos":"Preto","pretas":"Preto","branca":"Branco","brancos":"Branco","brancas":"Branco","vermelha":"Vermelho","vermelhos":"Vermelho","vermelhas":"Vermelho","roxa":"Roxo","prateada":"Prata","prateado":"Prata","mesclada":"Mesclado","colorida":"Colorido"}
        color=color_alias.get(norm(color),color.strip().title())
        name=(remainder[:color_match.start()]+" "+remainder[color_match.end():])
        name=re.sub(r"\b(?:cor|tamanho|tamanhos|qtd|quantidade)\b"," ",name,flags=re.I)
        name=re.sub(r"[,;:|]+"," ",name)
        name=re.sub(r"\s+"," ",name).strip(" -–—,;:")
        if not name:
            continue
        # Soma repetições do mesmo tamanho, em vez de descartar uma ocorrência.
        totals={}
        for size_value,qty in quantities:
            totals[size_value]=totals.get(size_value,0)+qty
        for size_value,qty in totals.items():
            outputs.append({"name":name,"category":default_category,"size":size_value,
                            "color":color,"qty":qty,"cost":None,"price":None})
    if outputs:
        if len(outputs)>100:
            raise ValueError("O limite é de 100 variações por cadastro.")
        return outputs
    return None


def parse_product_color_size_batch(raw, default_category=None):
    """Reconhece blocos simples: produto, cor e quantidades por tamanho em linhas separadas."""
    size_pattern=r"PP|P|M|G|GG|XG|XGG|XXG|EG|ÚNICO|UNICO|U|3[6-9]|4[0-9]|5[0-2]"
    qty_pattern=r"\d+|um|uma|dois|duas|tres|três|quatro|cinco|seis|sete|oito|nove|dez|onze|doze"
    number_words={"um":1,"uma":1,"dois":2,"duas":2,"tres":3,"quatro":4,"cinco":5,"seis":6,"sete":7,"oito":8,"nove":9,"dez":10,"onze":11,"doze":12}
    pair_re=re.compile(rf"(?<!\w)(?:(?P<qty>{qty_pattern})\s*=\s*(?P<size>{size_pattern})|(?P<size2>{size_pattern})\s*=\s*(?P<qty2>{qty_pattern}))(?!\w)",re.I)
    money_re=re.compile(r"^(?:R\s*\$\s*)?\d+[,.]\d{1,2}$",re.I)
    blocks=[b.strip() for b in re.split(r"\n\s*\n+",raw.replace("\r","")) if b.strip()]
    result=[]
    for block in blocks:
        lines=[re.sub(r"^[•*>-]\s*","",x.replace("\u00a0"," ").strip()) for x in block.splitlines() if x.strip()]
        if len(lines)<3:
            continue
        descriptive=[]; pairs=[]; prices=[]
        for line in lines:
            label=re.match(r"^(?:produto|nome|cor|cores|categoria|custo|preço de custo|preco de custo|venda|preço de venda|preco de venda)\s*[:=]\s*(.+)$",line,re.I)
            if label:
                key=norm(line.split(":",1)[0].split("=",1)[0])
                value=label.group(1).strip()
                if key in ("produto","nome"): descriptive.insert(0,value)
                elif key in ("cor","cores"): descriptive.append(value)
                elif key=="categoria": pass
                elif "custo" in key: prices.insert(0,("cost",value))
                else: prices.append(("price",value))
                continue
            if money_re.fullmatch(line.strip()):
                prices.append(("money",line.strip())); continue
            found=list(pair_re.finditer(norm(line)))
            if found:
                for m in found:
                    size=(m.group("size") or m.group("size2")).upper()
                    q=norm(m.group("qty") or m.group("qty2"))
                    qty=int(q) if q.isdigit() else number_words.get(q)
                    if qty is not None: pairs.append((size,qty))
                continue
            descriptive.append(line.strip(" :;,-"))
        if not pairs or len(descriptive)<2:
            continue
        name=descriptive[0].strip()
        color=" ".join(descriptive[1:]).strip()
        if not name or not color:
            continue
        cost=price=None
        if len(prices)>=2:
            vals=[v for _,v in prices]
            try: cost=str(parse_money(vals[0])); price=str(parse_money(vals[1]))
            except Exception: cost=price=None
        elif len(prices)==1 and prices[0][0]=="cost":
            try: cost=str(parse_money(prices[0][1]))
            except Exception: pass
        elif len(prices)==1 and prices[0][0]=="price":
            try: price=str(parse_money(prices[0][1]))
            except Exception: pass
        totals={}
        for size,qty in pairs: totals[size]=totals.get(size,0)+qty
        for size,qty in totals.items():
            result.append({"name":name,"category":default_category,"size":size,"color":color,
                           "qty":qty,"cost":cost,"price":price})
    if result:
        if len(result)>100: raise ValueError("O limite é de 100 variações por cadastro.")
        return result
    return None


def parse_batch(raw, default_category=None):
    grouped_items=parse_product_color_size_batch(raw,default_category)
    if grouped_items is not None: return grouped_items
    compact_items=parse_compact_size_batch(raw,default_category)
    if compact_items is not None: return compact_items
    arrow_items=parse_arrow_batch(raw,default_category)
    if arrow_items is not None: return arrow_items
    photo_items=parse_photo_flexible(raw,default_category)
    if photo_items is not None: return photo_items
    raw=raw.replace("\r","").strip()
    loose_items=parse_loose_batch(raw,default_category)
    if loose_items is not None: return loose_items
    row_items=parse_rows_batch(raw)
    if row_items is not None:
        return row_items
    flexible_items=parse_flexible_rows(raw)
    if flexible_items is not None:
        return flexible_items
    blocks=[b.strip() for b in re.split(r"\n\s*\n+",raw) if b.strip()]
    products=[]
    for block in blocks:
        lines=[x.strip(" •\t") for x in block.splitlines() if x.strip()]
        if not lines: continue
        name=lines[0].strip("#-* :")
        fields={}
        qty_by_color={}
        for line in lines[1:]:
            if ":" not in line: continue
            k,v=line.split(":",1); key=norm(k); val=v.strip()
            if key in ("produto","nome"): name=val
            elif key in ("categoria","categoria do produto"): fields["category"]=val
            elif key in ("tamanho","tamanhos"): fields["sizes"]=split_values(val)
            elif key in ("cor","cores"): fields["colors"]=split_values(val)
            elif key in ("custo","preco de custo","valor de custo"): fields["cost"]=val
            elif key in ("venda","preco","preco de venda"): fields["price"]=val
            elif key.startswith("quantidade") or key in ("qtd","estoque"):
                pairs=re.findall(r"([\wÀ-ÿ-]+)\s*=\s*(\d+)",val)
                if pairs: qty_by_color[key.replace("quantidades","").replace("quantidade","").strip() or "geral"]={norm(a):int(b) for a,b in pairs}
                else: fields["quantities"]=[int(x) for x in re.findall(r"\d+",val)]
            elif re.match(r"^[\wÀ-ÿ -]+$",k) and re.search(r"\w+\s*=\s*\d+",val):
                qty_by_color[norm(k)]={norm(a):int(b) for a,b in re.findall(r"([\wÀ-ÿ-]+)\s*=\s*(\d+)",val)}
        if not name or not fields.get("sizes") or not fields.get("colors") or "cost" not in fields or "price" not in fields:
            raise ValueError(f"Não consegui identificar todos os dados de '{name}'. Informe tamanhos, cores, custo e venda.")
        try:
            cost=parse_money(fields["cost"]); price=parse_money(fields["price"])
            if cost<0 or price<0: raise ValueError()
        except Exception: raise ValueError(f"Preço inválido em '{name}'. Use, por exemplo, 60,00.")
        sizes=fields["sizes"]; colors=fields["colors"]; variations=[]
        if qty_by_color:
            for color in colors:
                qmap=qty_by_color.get(norm(color),qty_by_color.get("geral"))
                if qmap is None: raise ValueError(f"Faltam quantidades para a cor {color} de '{name}'.")
                for size in sizes:
                    q=qmap.get(norm(size))
                    if q is None: raise ValueError(f"Falta a quantidade de {size}/{color} em '{name}'.")
                    variations.append({"name":name,"category":fields.get("category"),"size":size,"color":color,"qty":q,"cost":str(cost),"price":str(price)})
        elif fields.get("quantities") and len(fields["quantities"])==len(sizes)*len(colors):
            vals=fields["quantities"]; idx=0
            for color in colors:
                for size in sizes:
                    variations.append({"name":name,"category":fields.get("category"),"size":size,"color":color,"qty":vals[idx],"cost":str(cost),"price":str(price)});idx+=1
        elif fields.get("quantities") and len(colors)==1 and len(fields["quantities"])==len(sizes):
            for size,q in zip(sizes,fields["quantities"]):
                variations.append({"name":name,"category":fields.get("category"),"size":size,"color":colors[0],"qty":q,"cost":str(cost),"price":str(price)})
        else:
            raise ValueError(f"Informe quantidades por tamanho e cor para '{name}'. Ex.: Preto: P=2, M=3.")
        products.extend(variations)
    if not products: raise ValueError("Não encontrei produtos na mensagem.")
    if len(products)>100: raise ValueError("O limite é de 100 variações por cadastro.")
    return products

async def resolve_batch_prices(items, data):
    """Completa preços ausentes com valores consistentes já cadastrados."""
    p=await db()
    async with p.acquire() as c:
        categories=await c.fetch("SELECT id,name FROM categories ORDER BY name")
        for item in items:
            category_name=(item.get("category") or data.get("batch_category_name") or "").strip()
            product_name=item["name"].strip()
            if not category_name:
                inferred=infer_category_name(product_name)
                if inferred:
                    # Reaproveita categoria existente equivalente antes de criar uma nova.
                    match=next((r["name"] for r in categories if norm(r["name"])==norm(inferred)),None)
                    category_name=match or inferred
                    item["category"]=category_name
            # Prioridade 1: histórico do próprio produto.
            rows=await c.fetch("""
                SELECT MIN(cost) AS min_cost,MAX(cost) AS max_cost,
                       MIN(price) AS min_price,MAX(price) AS max_price,
                       COUNT(*) AS n
                FROM variants WHERE lower(trim(product_name))=lower(trim($1))
            """,product_name)
            row=rows[0] if rows else None
            source="produto"
            # Prioridade 2: preços padronizados da categoria reconhecida.
            if (not row or row["n"]==0 or
                (item.get("cost") is None and row["min_cost"] != row["max_cost"]) or
                (item.get("price") is None and row["min_price"] != row["max_price"])):
                catrow=None
                if category_name:
                    catrow=await c.fetchrow("""
                        SELECT MIN(v.cost) AS min_cost,MAX(v.cost) AS max_cost,
                               MIN(v.price) AS min_price,MAX(v.price) AS max_price,
                               COUNT(v.id) AS n
                        FROM variants v JOIN categories cat ON cat.id=v.category_id
                        WHERE lower(trim(cat.name))=lower(trim($1))
                    """,category_name)
                if catrow and catrow["n"]:
                    if not row or row["n"]==0:
                        row=catrow; source="categoria"
                    else:
                        # Preserva qualquer preço uniforme do produto; completa apenas o que faltar pela categoria.
                        if item.get("cost") is None and row["min_cost"] == row["max_cost"]:
                            pass
                        elif item.get("cost") is None and catrow["min_cost"] == catrow["max_cost"]:
                            row=dict(row); row["min_cost"]=catrow["min_cost"]; row["max_cost"]=catrow["max_cost"]
                        if item.get("price") is None and row["min_price"] != row["max_price"] and catrow["min_price"] == catrow["max_price"]:
                            row=dict(row); row["min_price"]=catrow["min_price"]; row["max_price"]=catrow["max_price"]
                elif catrow and catrow["n"]==0:
                    catrow=None
            if row and row["n"]:
                if item.get("cost") is None and row["min_cost"] == row["max_cost"]:
                    item["cost"]=str(row["min_cost"])
                    item["cost_source"]=source
                if item.get("price") is None and row["min_price"] == row["max_price"]:
                    item["price"]=str(row["min_price"])
                    item["price_source"]=source
            missing=[]
            if item.get("cost") is None: missing.append("custo")
            if item.get("price") is None: missing.append("venda")
            # Preços ausentes permanecem pendentes; o fluxo conversará com o usuário.
    return items

async def show_batch_preview(m,state,items):
    await state.update_data(batch_items=items)
    await state.set_state(B.preview)
    lines=["🧠 PRÉVIA DO CADASTRO",f"Variações identificadas: {len(items)}",""]
    for x in items[:35]:
        lines.append(f"• {x['name']} | {x.get('category') or 'Sem categoria'} | {x['color']} | {x['size']} | Qtd {x['qty']} | Custo {money(x['cost'])} | Venda {money(x['price'])}")
    if len(items)>35: lines.append(f"... e mais {len(items)-35} variações.")
    lines.append("\nConfira tudo. Só será salvo depois da confirmação.")
    await m.answer("\n".join(lines),reply_markup=keyboard([("✅ Confirmar cadastro","batchsave"),("❌ Cancelar","batchcancel")]))

async def ask_next_batch_price(m,state):
    data=await state.get_data()
    items=data.get("batch_items",[])
    # A fila é criada uma única vez e preservada entre as respostas.
    # Recriá-la a cada mensagem fazia o bot voltar sempre ao primeiro produto.
    queue=data.get("batch_price_queue")
    if queue is None:
        queue=[]
        seen=set()
        for item in items:
            key=norm(item["name"])
            if key in seen: continue
            seen.add(key)
            missing=[]
            group=[x for x in items if norm(x["name"])==key]
            if any(x.get("cost") is None for x in group): missing.append("custo")
            if any(x.get("price") is None for x in group): missing.append("venda")
            if missing: queue.append({"name":item["name"],"missing":missing})
        await state.update_data(batch_price_queue=queue,batch_price_index=0)
        data=await state.get_data()
    idx=int(data.get("batch_price_index",0))
    queue=data.get("batch_price_queue",[])
    while idx < len(queue) and not queue[idx].get("missing"):
        idx += 1
    if idx >= len(queue):
        await state.update_data(batch_price_index=idx)
        await show_batch_preview(m,state,items)
        return
    await state.update_data(batch_price_index=idx)
    current=queue[idx]
    name=current["name"]
    group=[x for x in items if norm(x["name"])==norm(name)]
    if "custo" in current["missing"]:
        await state.set_state(B.price_cost)
        await m.answer(
            f"💰 Não encontrei um preço de custo confirmado para *{name}*.\\n"
            "Informe o custo unitário (ex.: 55 ou 55,00). Esse valor será aplicado às variações deste produto.",
            parse_mode="Markdown"
        )
    else:
        sources={x.get("cost_source") for x in group if x.get("cost") is not None and x.get("cost_source")}
        if sources:
            source_label="cadastro do produto" if "produto" in sources else "cadastro da categoria"
            intro=f"O custo foi recuperado do {source_label}"
        else:
            intro="O custo consta nos dados reconhecidos"
        await state.set_state(B.price_sale)
        await m.answer(
            f"💰 {intro} para *{name}*, mas falta o preço de venda.\\n"
            "Informe o preço de venda unitário (ex.: 89,90).",
            parse_mode="Markdown"
        )

async def finalize_batch_preview(m,state,items,data):
    items=await resolve_batch_prices(items,data)
    # Inicia uma fila limpa para esta operação de cadastro.
    await state.update_data(batch_items=items,batch_price_queue=None,batch_price_index=0)
    await ask_next_batch_price(m,state)

async def batch_price_cost(m,state):
    try:
        value=parse_money(m.text.strip())
        if value<0: raise ValueError()
    except Exception:
        await m.answer("Preço inválido. Informe o custo em reais, por exemplo: 55 ou 55,00.")
        return
    data=await state.get_data()
    queue=data.get("batch_price_queue",[])
    idx=int(data.get("batch_price_index",0))
    if idx>=len(queue): await m.answer("Etapa de preços não encontrada. Recomece o cadastro.");return
    name=queue[idx]["name"]
    items=data.get("batch_items",[])
    for item in items:
        if norm(item["name"])==norm(name): item["cost"]=str(value)
    queue[idx]["missing"]=[x for x in queue[idx]["missing"] if x!="custo"]
    await state.update_data(batch_items=items,batch_price_queue=queue)
    if "venda" in queue[idx]["missing"]:
        await state.set_state(B.price_sale)
        await m.answer(f"Agora informe o preço de venda de *{name}* (ex.: 89,90).",parse_mode="Markdown")
    else:
        await state.update_data(batch_price_index=idx+1)
        await ask_next_batch_price(m,state)

async def batch_price_sale(m,state):
    try:
        value=parse_money(m.text.strip())
        if value<0: raise ValueError()
    except Exception:
        await m.answer("Preço inválido. Informe o preço de venda em reais, por exemplo: 89,90.")
        return
    data=await state.get_data()
    queue=data.get("batch_price_queue",[])
    idx=int(data.get("batch_price_index",0))
    if idx>=len(queue): await m.answer("Etapa de preços não encontrada. Recomece o cadastro.");return
    name=queue[idx]["name"]
    items=data.get("batch_items",[])
    for item in items:
        if norm(item["name"])==norm(name): item["price"]=str(value)
    queue[idx]["missing"]=[x for x in queue[idx]["missing"] if x!="venda"]
    await state.update_data(batch_items=items,batch_price_queue=queue,batch_price_index=idx+1)
    await ask_next_batch_price(m,state)

async def send_batch_preview(m,state,raw):
    data=await state.get_data()
    try:
        items=parse_batch(raw,data.get('batch_category_name'))
        p=await db()
        async with p.acquire() as c:
            cats=await c.fetch("SELECT id,name FROM categories ORDER BY name")
        existing={norm(r["name"]):r["name"] for r in cats}
        missing=set()
        for item in items:
            explicit=(item.get("category") or "").strip()
            selected=(data.get("batch_category_name") or "").strip()
            if explicit:
                candidate=explicit
            elif selected:
                candidate=selected
            else:
                inferred=infer_category_name(item["name"])
                candidate=existing.get(norm(inferred),item["name"].strip()) if inferred else item["name"].strip()
            if norm(candidate) in existing:
                item["category"]=existing[norm(candidate)]
            else:
                item["category"]=candidate
                missing.add(candidate)
    except ValueError as e:
        await m.answer("⚠️ "+str(e)+"\n\nEnvie a lista corrigida ou use /cancelar.")
        return
    await state.update_data(batch_items=items,batch_missing_categories=sorted(missing),batch_create_categories=False)
    if missing:
        names="\n".join("• "+name for name in sorted(missing))
        await state.set_state(B.category_decision)
        await m.answer(
            "🏷️ Não encontrei estas categorias no seu cadastro:\n\n"+names+
            "\n\nDeseja criar essas categorias agora e cadastrar cada produto dentro da categoria correspondente?",
            reply_markup=keyboard([("✅ Criar categorias e continuar","batchcats:create"),("➡️ Cadastrar sem categoria","batchcats:skip"),("❌ Cancelar","batchcancel")])
        )
        return
    await finalize_batch_preview(m,state,items,data)

async def batch_begin(q,state):
    await state.clear()
    p=await db()
    async with p.acquire() as c: cats=await c.fetch("SELECT id,name FROM categories ORDER BY name")
    buttons=[(r["name"],f"batchcat:{r['id']}") for r in cats[:70]]
    buttons.append(("📌 Categoria informada no texto / criar automaticamente","batchcat:auto"))
    buttons.append(("⬅️ Menu","home"))
    await state.set_state(B.category)
    await q.message.answer("🧠 CADASTRO EM LOTE\n\nEscolha uma categoria existente ou deixe que o texto informe/crie a categoria automaticamente. Se você escrever uma categoria na lista, ela terá prioridade.",reply_markup=keyboard(buttons))
    await q.answer()

async def batch_choose_category(q,state,category_id):
    category_name=None
    if category_id:
        p=await db()
        async with p.acquire() as c: category_name=await c.fetchval("SELECT name FROM categories WHERE id=$1",category_id)
        if not category_name:
            await q.answer("Categoria não encontrada.",show_alert=True)
            return
    await state.update_data(batch_category_id=category_id,batch_category_name=category_name)
    await state.set_state(B.text)
    await q.message.answer("Envie a lista em texto, sem precisar seguir um modelo rígido.\n\nExemplo:\nTexturizada\nCamisas Texturizada\nBege (gola branca)\n1= M, 1=GG\n40,00\n79,90\n\nSe enviar vários produtos, separe cada produto com uma linha em branco. A categoria escrita no texto substitui a escolhida; se for nova, será criada automaticamente. Vou mostrar uma prévia antes de salvar. Digite /cancelar para sair.")
    await q.answer()

async def batch_text(m,state):
    await send_batch_preview(m,state,m.text or "")

async def photo_help(q,state):
    await state.clear()
    await q.message.answer("📷 Envie uma foto nítida da sua lista, com boa iluminação e sem cortes. Vou tentar ler o texto com OCR gratuito e mostrar uma prévia antes de salvar.\n\nA leitura de letra manuscrita pode falhar; confira especialmente números, tamanhos e preços. Se algo não ficar claro, o cadastro não será confirmado automaticamente.")
    await q.answer()

async def telegram_retry(method, *args, **kwargs):
    for attempt in range(3):
        try:
            return await method(*args, **kwargs)
        except (TelegramNetworkError, asyncio.TimeoutError) as exc:
            if attempt == 2:
                raise
            logging.warning('Falha temporária na conexão com Telegram; tentativa %s/3: %s', attempt + 2, exc)
            await asyncio.sleep(2 * (attempt + 1))

async def safe_photo_reply(m, text, **kwargs):
    try:
        return await telegram_retry(m.answer, text, **kwargs)
    except Exception:
        logging.exception('Não foi possível enviar resposta sobre a foto.')
        return None

def read_handwriting(img):
    """Leitura local em poucas variantes para evitar demora no processamento."""
    base=ImageOps.exif_transpose(img).convert("L")
    w,h=base.size
    if w < 1800:
        scale=min(2.5,1800/max(w,1))
        base=base.resize((int(w*scale),int(h*scale)),Image.Resampling.LANCZOS)
    base=ImageOps.autocontrast(base,cutoff=1)
    sharp=base.filter(ImageFilter.UnsharpMask(radius=2,percent=160,threshold=3))
    variants=[sharp,ImageOps.grayscale(sharp).point(lambda px:255 if px>165 else 0)]
    candidates=[]
    for variant in variants:
        for psm in (6,11):
            config=f"--oem 1 --psm {psm}"
            data=pytesseract.image_to_data(variant,lang="por+eng",config=config,output_type=pytesseract.Output.DICT)
            text_value=pytesseract.image_to_string(variant,lang="por+eng",config=config).strip()
            if text_value:
                confidences=[]
                for value,word in zip(data.get("conf",[]),data.get("text",[])):
                    try:
                        score=float(value)
                        if score>=0 and str(word).strip(): confidences.append(score)
                    except (TypeError,ValueError):
                        pass
                avg=sum(confidences)/len(confidences) if confidences else 0
                word_count=sum(1 for word in data.get("text",[]) if str(word).strip())
                candidates.append((avg*min(word_count,30)+min(len(text_value),500)*0.03,text_value))
    return max(candidates,key=lambda item:item[0])[1] if candidates else ""


async def photo_batch(m,state):
    if not m.photo:
        await safe_photo_reply(m, 'Envie uma imagem como foto.')
        return

    sent = await safe_photo_reply(m, '📷 Foto recebida! Estou melhorando a imagem e tentando ler a lista. Aguarde um instante...')
    if sent is None:
        logging.error('Não foi possível confirmar o recebimento da foto.')
        return

    try:
        file = await telegram_retry(m.bot.get_file, m.photo[-1].file_id)
        stream = io.BytesIO()
        await telegram_retry(m.bot.download_file, file.file_path, destination=stream)
        stream.seek(0)
        img = Image.open(stream)
        text_read = await asyncio.to_thread(read_handwriting, img.copy())
        if not text_read.strip():
            await safe_photo_reply(m, 'Não consegui identificar texto nessa imagem. Tente uma foto mais nítida ou envie a lista digitada.')
            return
        await safe_photo_reply(m, '📝 Texto reconhecido pela foto:\n\n' + text_read[:3500], parse_mode=None)
        await state.set_state(B.text)
        await send_batch_preview(m,state,text_read)
    except Exception:
        logging.exception('Falha no processamento da foto.')
        await safe_photo_reply(m, '⚠️ Tive uma falha temporária ao processar ou responder sobre essa foto. Tente enviá-la novamente em alguns instantes. Se preferir, envie a lista digitada.')

async def batch_save(q,state):
    data=await state.get_data();items=data.get("batch_items",[])
    if not items:
        await state.clear();await q.message.answer("Prévia não encontrada. Comece novamente.",reply_markup=menu());await q.answer();return
    data=await state.get_data()
    p=await db();saved=0;duplicates=0;new_rows=[];created_categories=set()
    async with p.acquire() as c:
        async with c.transaction():
            for x in items:
                category_name=(x.get("category") or data.get("batch_category_name") or "").strip()
                cat_id=None
                if category_name:
                    cat_id=await c.fetchval("SELECT id FROM categories WHERE lower(name)=lower($1)",category_name)
                    if cat_id is None:
                        cat_id=await c.fetchval("INSERT INTO categories(name) VALUES($1) RETURNING id",category_name)
                        created_categories.add(category_name)
                r=await c.fetchrow("INSERT INTO variants(category_id,product_name,size,color,quantity,cost,price) VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT(product_name,size,color) DO NOTHING RETURNING *",cat_id,x["name"],x["size"],x["color"],x["qty"],Decimal(x["cost"]),Decimal(x["price"]))
                if r:
                    if x["qty"]: await c.execute("INSERT INTO movements(variant_id,kind,quantity,note) VALUES($1,'ENTRADA',$2,'Cadastro em lote')",r["id"],x["qty"])
                    saved+=1;new_rows.append(r)
                else: duplicates+=1
    await state.clear()
    cats_note=("\nCategorias criadas: "+", ".join(sorted(created_categories))) if created_categories else ""
    await q.message.answer(f"✅ Cadastro em lote concluído!\\nNovas variações: {saved}\\nJá existentes ignoradas: {duplicates}{cats_note}",reply_markup=menu())
    for r in new_rows: await alert(q.bot,r)
    await q.answer()

async def batch_cancel(q,state):
    await state.clear();await q.message.answer("Cadastro em lote cancelado. Nada foi salvo.",reply_markup=menu());await q.answer()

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
    async with p.acquire() as c:
        cats=await c.fetch("""
            SELECT c.id,c.name,COUNT(DISTINCT v.product_name) AS products,
                   COUNT(v.id) AS variations,SUM(v.quantity) AS units
            FROM categories c LEFT JOIN variants v ON v.category_id=c.id
            GROUP BY c.id,c.name ORDER BY c.name
        """)
        uncategorized=await c.fetchrow("""
            SELECT COUNT(DISTINCT product_name) AS products,COUNT(*) AS variations,
                   COALESCE(SUM(quantity),0) AS units
            FROM variants WHERE category_id IS NULL
        """)
        total=await c.fetchval("SELECT COUNT(*) FROM variants")
    if not total:
        await t.answer("📦 Estoque vazio. Cadastre seu primeiro produto.",reply_markup=menu())
        return
    buttons=[(f"📁 {r['name']} ({r['products']} produtos)",f"stockcat:{r['id']}") for r in cats if r["variations"]]
    if uncategorized["variations"]:
        buttons.append((f"📁 Sem categoria ({uncategorized['products']} produtos)","stockcat:0"))
    buttons.append(("⬅️ Menu","home"))
    await t.answer("📦 CONSULTAR ESTOQUE\n\nEscolha uma categoria para visualizar os produtos.\n\n"+f"Total: {total} variações cadastradas.",reply_markup=keyboard(buttons))

async def stock_category(q,state,category_id):
    p=await db()
    async with p.acquire() as c:
        if category_id:
            cat=await c.fetchrow("SELECT id,name FROM categories WHERE id=$1",category_id)
            if not cat:
                await q.answer("Categoria não encontrada.",show_alert=True)
                return
            rows=await c.fetch("""
                SELECT product_name,COUNT(*) AS variations,SUM(quantity) AS units
                FROM variants WHERE category_id=$1
                GROUP BY product_name ORDER BY product_name
            """,category_id)
            title=cat["name"]
        else:
            title="Sem categoria"
            rows=await c.fetch("""
                SELECT product_name,COUNT(*) AS variations,SUM(quantity) AS units
                FROM variants WHERE category_id IS NULL
                GROUP BY product_name ORDER BY product_name
            """)
    if not rows:
        await q.message.answer(f"Não há produtos em {title}.",reply_markup=keyboard([("⬅️ Categorias","stock"),("⬅️ Menu","home")]))
        await q.answer()
        return
    options=[{"name":r["product_name"],"category_id":category_id} for r in rows]
    await state.update_data(stock_options=options,stock_category_name=title)
    buttons=[(f"👕 {r['product_name']} · {r['variations']} var. · {r['units']} un.",f"stockprod:{i}") for i,r in enumerate(rows[:80])]
    buttons.extend([("⬅️ Categorias","stock"),("⬅️ Menu","home")])
    await q.message.answer(f"📁 {title.upper()}\n\nEscolha um produto para ver as cores e os tamanhos agrupados:",reply_markup=keyboard(buttons))
    await q.answer()

async def stock_product(q,state,index):
    data=await state.get_data()
    options=data.get("stock_options",[])
    if index<0 or index>=len(options):
        await q.answer("Produto não encontrado. Abra a categoria novamente.",show_alert=True)
        return
    item=options[index]
    p=await db()
    async with p.acquire() as c:
        if item["category_id"]:
            rows=await c.fetch("""
                SELECT * FROM variants WHERE category_id=$1 AND product_name=$2
                ORDER BY lower(color),
                CASE upper(size) WHEN 'PP' THEN 1 WHEN 'P' THEN 2 WHEN 'M' THEN 3
                WHEN 'G' THEN 4 WHEN 'GG' THEN 5 WHEN 'XG' THEN 6
                WHEN 'XGG' THEN 7 WHEN 'XXG' THEN 8 WHEN 'U' THEN 9
                WHEN 'ÚNICO' THEN 9 ELSE 10 END, size
            """,item["category_id"],item["name"])
        else:
            rows=await c.fetch("""
                SELECT * FROM variants WHERE category_id IS NULL AND product_name=$1
                ORDER BY lower(color),
                CASE upper(size) WHEN 'PP' THEN 1 WHEN 'P' THEN 2 WHEN 'M' THEN 3
                WHEN 'G' THEN 4 WHEN 'GG' THEN 5 WHEN 'XG' THEN 6
                WHEN 'XGG' THEN 7 WHEN 'XXG' THEN 8 WHEN 'U' THEN 9
                WHEN 'ÚNICO' THEN 9 ELSE 10 END, size
            """,item["name"])
    if not rows:
        await q.message.answer("Não encontrei as variações desse produto.")
        await q.answer()
        return
    out=[f"👕 {item['name'].upper()}",f"Categoria: {data.get('stock_category_name','')}",f"Variações: {len(rows)} | Unidades: {sum(r['quantity'] for r in rows)}",""]
    current_color=None
    for r in rows:
        if r["color"].casefold()!=current_color:
            current_color=r["color"].casefold()
            out.append(f"\n🎨 {r['color']}")
        out.append(f"  {r['size']}: {r['quantity']} un.  |  {r['code']}  |  Custo {money(r['cost'])}  |  Venda {money(r['price'])}")
    await q.message.answer("\n".join(out),reply_markup=keyboard([("⬅️ Produtos da categoria",f"stockcat:{item['category_id'] or 0}"),("⬅️ Categorias","stock"),("⬅️ Menu","home")]))
    await q.answer()
async def organize_begin(q,state):
    await state.clear()
    p=await db()
    async with p.acquire() as c:
        cats=await c.fetch("SELECT id,name FROM categories ORDER BY name")
    if not cats:
        await q.message.answer("Ainda não há categorias. Crie uma categoria primeiro.",reply_markup=menu())
        await q.answer()
        return
    opts=[(r["name"],f"orgcat:{r['id']}") for r in cats]
    opts.append(("⬅️ Menu","home"))
    await q.message.answer("🗂️ ORGANIZAR PRODUTOS\n\nEscolha a categoria para a qual deseja mover produtos:",reply_markup=keyboard(opts))
    await q.answer()

async def organize_choose_category(q,state,category_id):
    p=await db()
    async with p.acquire() as c:
        cat=await c.fetchrow("SELECT id,name FROM categories WHERE id=$1",category_id)
        if not cat:
            await q.message.answer("Categoria não encontrada. Abra a opção novamente.")
            await q.answer()
            return
        rows=await c.fetch("""
            SELECT lower(v.product_name) AS product_key, MIN(v.product_name) AS product_name,
                   COUNT(*) AS variations,
                   string_agg(DISTINCT COALESCE(cat.name,'Sem categoria'), ', ' ORDER BY COALESCE(cat.name,'Sem categoria')) AS current_categories
            FROM variants v
            LEFT JOIN categories cat ON cat.id=v.category_id
            WHERE v.category_id IS DISTINCT FROM $1
            GROUP BY lower(v.product_name)
            ORDER BY MIN(v.product_name)
        """,category_id)
    if not rows:
        await q.message.answer(f"Todos os produtos já estão na categoria {cat['name']}.",reply_markup=menu())
        await q.answer()
        return
    options=[{"key":r["product_key"],"name":r["product_name"]} for r in rows]
    await state.update_data(org_category_id=category_id,org_category_name=cat["name"],org_options=options)
    buttons=[]
    for i,r in enumerate(rows[:80]):
        buttons.append((f"{r['product_name']} ({r['variations']} var.)",f"orgpick:{i}"))
    buttons.append(("⬅️ Escolher outra categoria","orgbegin"))
    buttons.append(("⬅️ Menu","home"))
    await q.message.answer(f"Categoria selecionada: {cat['name']}\n\nEscolha o produto. Todas as cores e tamanhos desse produto serão movidos juntos. Os códigos, quantidades e preços serão preservados.",reply_markup=keyboard(buttons))
    await q.answer()

async def organize_move_product(q,state,index):
    data=await state.get_data()
    options=data.get("org_options",[])
    try:
        item=options[index]
        category_id=int(data["org_category_id"])
    except (IndexError,KeyError,TypeError,ValueError):
        await q.message.answer("Essa seleção expirou. Inicie a organização novamente.")
        await q.answer()
        return
    p=await db()
    async with p.acquire() as c:
        async with c.transaction():
            result=await c.execute("UPDATE variants SET category_id=$1 WHERE lower(product_name)=$2 AND category_id IS DISTINCT FROM $1",category_id,item["key"])
            count=int(result.split()[-1])
    await state.clear()
    await q.message.answer(f"✅ Produto organizado!\n\nProduto: {item['name']}\nCategoria: {data['org_category_name']}\nVariações atualizadas: {count}\n\nNenhum código, estoque, tamanho, cor ou preço foi alterado.",reply_markup=keyboard([("🗂️ Organizar outro produto","orgbegin"),("⬅️ Menu","home")]))
    await q.answer()

async def edit_product_begin(q,state):
    await state.clear()
    await state.set_state(E.search)
    await q.message.answer("✏️ EDITAR PRODUTO\n\nDigite o nome do produto ou o código TDH-000001 para localizar o cadastro:")
    await q.answer()

async def edit_product_search(m,state):
    term=(m.text or "").strip()
    if not term:
        await m.answer("Digite um nome ou código válido.")
        return
    p=await db()
    async with p.acquire() as c:
        rows=await c.fetch("""
            SELECT id,code,product_name,size,color,quantity,cost,price
            FROM variants
            WHERE code ILIKE $1 OR product_name ILIKE $2
            ORDER BY product_name,size,color LIMIT 80
        """,term,f"%{term}%")
    if not rows:
        await m.answer("Não encontrei esse produto. Confira o nome ou código e tente novamente.")
        return
    opts=[{"id":r["id"],"code":r["code"],"name":r["product_name"],"size":r["size"],"color":r["color"],
           "quantity":r["quantity"],"cost":str(r["cost"]),"price":str(r["price"])} for r in rows]
    await state.update_data(edit_options=opts)
    buttons=[(f"{x['name']} | {x['color']} | {x['size']} ({x['code']})",f"editvar:{i}") for i,x in enumerate(opts)]
    buttons.append(("Cancelar","home"))
    await m.answer("Selecione a variação exata que deseja editar:",reply_markup=keyboard(buttons))

async def edit_product_fields(q,state,index):
    data=await state.get_data()
    opts=data.get("edit_options",[])
    try: item=opts[index]
    except (IndexError,TypeError): item=None
    if not item:
        await q.message.answer("Seleção expirada. Inicie a edição novamente.")
        await q.answer()
        return
    await state.update_data(edit_item=item)
    buttons=[
        ("Nome do produto","editfield:name"),
        ("Cor","editfield:color"),
        ("Tamanho","editfield:size"),
        ("Preço de custo","editfield:cost"),
        ("Preço de venda","editfield:price"),
        ("Cancelar","home")
    ]
    await q.message.answer(
        f"Produto: {item['name']}\nCor: {item['color']} | Tamanho: {item['size']}\nCódigo: {item['code']}\nQuantidade atual: {item['quantity']}\nCusto: {money(item['cost'])} | Venda: {money(item['price'])}\n\nO que deseja editar?",
        reply_markup=keyboard(buttons))
    await q.answer()

async def edit_product_field_prompt(q,state,field):
    labels={"name":"nome do produto","color":"cor","size":"tamanho","cost":"preço de custo","price":"preço de venda"}
    if field not in labels:
        await q.answer("Campo inválido.",show_alert=True)
        return
    await state.update_data(edit_field=field)
    await state.set_state(E.value)
    await q.message.answer(f"Digite o novo {labels[field]}:")
    await q.answer()

async def edit_product_value(m,state):
    data=await state.get_data()
    item=data.get("edit_item")
    field=data.get("edit_field")
    value=(m.text or "").strip()
    if not item or not field or not value:
        await m.answer("Não consegui identificar a edição. Inicie novamente.")
        return
    if field=="cost" or field=="price":
        try:
            parsed=parse_money(value)
            if parsed<0: raise ValueError()
            value=str(parsed)
        except Exception:
            await m.answer("Preço inválido. Digite, por exemplo, 55,00.")
            return
    else:
        value=value[:100 if field=="name" else 40].strip()
        if field=="size": value=value.upper()
    labels={"name":"Nome","color":"Cor","size":"Tamanho","cost":"Custo","price":"Venda"}
    await state.update_data(edit_new_value=value)
    await state.set_state(E.value)
    old=item[field]
    display_old=money(old) if field in ("cost","price") else old
    display_new=money(value) if field in ("cost","price") else value
    await m.answer(
        f"CONFIRMAR EDIÇÃO\n\nCódigo: {item['code']}\nCampo: {labels[field]}\nAtual: {display_old}\nNovo: {display_new}\n\nConfirma a alteração?",
        reply_markup=keyboard([("✅ Salvar alteração","editsave"),("❌ Cancelar","editcancel")])
    )

async def edit_product_save(q,state):
    data=await state.get_data()
    item=data.get("edit_item"); field=data.get("edit_field"); value=data.get("edit_new_value")
    allowed={"name":"product_name","color":"color","size":"size","cost":"cost","price":"price"}
    if not item or field not in allowed or value is None:
        await q.message.answer("Edição expirada. Inicie novamente.")
        await q.answer()
        return
    column=allowed[field]
    p=await db()
    try:
        async with p.acquire() as c:
            async with c.transaction():
                if field=="name":
                    rows=await c.fetch("UPDATE variants SET product_name=$1 WHERE product_name=$2 RETURNING *",value,item["name"])
                    r=rows[0] if rows else None
                    changed=len(rows)
                else:
                    r=await c.fetchrow(f"UPDATE variants SET {column}=$1 WHERE id=$2 RETURNING *",Decimal(value) if field in ("cost","price") else value,item["id"])
                    changed=1 if r else 0
    except asyncpg.UniqueViolationError:
        await q.message.answer("⚠️ Essa alteração criaria uma combinação duplicada de produto, cor e tamanho. Nenhum dado foi alterado. Escolha outro valor.")
        await q.answer()
        return
    except Exception:
        logging.exception("Falha ao editar produto.")
        await q.message.answer("Não consegui salvar a alteração. Nenhum outro dado foi modificado.")
        await q.answer()
        return
    await state.clear()
    await q.message.answer(
        f"✅ Produto atualizado!\n\n{r['product_name']} | {r['color']} | {r['size']}\nCódigo: {r['code']}\nQuantidade: {r['quantity']}\nCusto: {money(r['cost'])} | Venda: {money(r['price'])}",
        reply_markup=keyboard([("✏️ Editar outro produto","editbegin"),("⬅️ Menu","home")])
    )
    await q.answer()

async def edit_category_begin(q,state):
    await state.clear()
    p=await db()
    async with p.acquire() as c:
        rows=await c.fetch("SELECT id,name FROM categories ORDER BY name")
    if not rows:
        await q.message.answer("Não há categorias cadastradas para editar.",reply_markup=menu())
        await q.answer()
        return
    buttons=[(r["name"],f"editcat:{r['id']}") for r in rows]
    buttons.append(("Cancelar","home"))
    await q.message.answer("📝 EDITAR CATEGORIA\n\nEscolha a categoria cujo nome deseja corrigir:",reply_markup=keyboard(buttons))
    await q.answer()

async def edit_category_select(q,state,category_id):
    p=await db()
    async with p.acquire() as c:
        row=await c.fetchrow("SELECT id,name FROM categories WHERE id=$1",category_id)
        count=await c.fetchval("SELECT COUNT(*) FROM variants WHERE category_id=$1",category_id)
    if not row:
        await q.message.answer("Categoria não encontrada. Abra a opção novamente.")
        await q.answer()
        return
    await state.update_data(edit_category_id=category_id,edit_category_old=row["name"])
    await state.set_state(E.category_name)
    await q.message.answer(f"Categoria atual: {row['name']}\nProdutos/variações vinculados: {count}\n\nDigite o novo nome da categoria:")
    await q.answer()

async def edit_category_save(m,state):
    data=await state.get_data()
    name=(m.text or "").strip()[:60]
    if not name:
        await m.answer("Digite um nome válido.")
        return
    p=await db()
    try:
        async with p.acquire() as c:
            row=await c.fetchrow("UPDATE categories SET name=$1 WHERE id=$2 RETURNING id,name",name,data["edit_category_id"])
    except asyncpg.UniqueViolationError:
        await m.answer("Já existe uma categoria com esse nome. Digite outro nome:")
        return
    except Exception:
        logging.exception("Falha ao renomear categoria.")
        await m.answer("Não consegui alterar o nome da categoria.")
        return
    await state.clear()
    await m.answer(f"✅ Categoria renomeada!\n\nNome anterior: {data['edit_category_old']}\nNovo nome: {row['name']}\n\nOs produtos vinculados continuam nessa categoria.",reply_markup=keyboard([("📝 Editar outra categoria","editcatbegin"),("⬅️ Menu","home")]))
    
async def delete_category_begin(q,state):
    await state.clear()
    p=await db()
    async with p.acquire() as c:
        rows=await c.fetch("""
            SELECT c.id,c.name,COUNT(v.id) AS variations
            FROM categories c LEFT JOIN variants v ON v.category_id=c.id
            GROUP BY c.id,c.name ORDER BY c.name
        """)
    if not rows:
        await q.message.answer("Não há categorias cadastradas para excluir.",reply_markup=menu())
    else:
        buttons=[(f"🗑️ {r['name']} ({r['variations']} var.)",f"delcat:{r['id']}") for r in rows]
        buttons.append(("Cancelar","home"))
        await q.message.answer("🗑️ EXCLUIR CATEGORIA\n\nEscolha a categoria. Os produtos vinculados serão preservados e ficarão sem categoria.",reply_markup=keyboard(buttons))
    await q.answer()

async def delete_category_confirm(q,category_id):
    p=await db()
    async with p.acquire() as c:
        row=await c.fetchrow("SELECT id,name FROM categories WHERE id=$1",category_id)
        count=await c.fetchval("SELECT COUNT(*) FROM variants WHERE category_id=$1",category_id)
    if not row:
        await q.answer("Categoria não encontrada.",show_alert=True); return
    await q.message.answer(
        f"⚠️ Confirma excluir a categoria *{row['name']}*?\n\n"
        f"{count} variação(ões) de produto serão mantidas no estoque, mas ficarão sem categoria.\n\n"
        "Essa ação não pode ser desfeita.",
        reply_markup=keyboard([("✅ Sim, excluir categoria",f"delcatyes:{category_id}"),("❌ Não, cancelar","categories")])
    )
    await q.answer()

async def delete_category_apply(q,category_id):
    p=await db()
    async with p.acquire() as c:
        async with c.transaction():
            row=await c.fetchrow("SELECT id,name FROM categories WHERE id=$1 FOR UPDATE",category_id)
            if not row:
                await q.answer("Categoria não encontrada.",show_alert=True); return
            await c.execute("UPDATE variants SET category_id=NULL WHERE category_id=$1",category_id)
            await c.execute("DELETE FROM categories WHERE id=$1",category_id)
    await q.message.answer(f"✅ Categoria *{row['name']}* excluída. Os produtos e quantidades foram preservados em “Sem categoria”.",reply_markup=keyboard([("🏷️ Categorias","categories"),("⬅️ Menu","home")]))
    await q.answer("Categoria excluída.")

async def delete_product_begin(q,state):
    await state.clear()
    p=await db()
    async with p.acquire() as c:
        rows=await c.fetch("""
            SELECT product_name,COUNT(*) AS variations,COALESCE(SUM(quantity),0) AS units
            FROM variants GROUP BY product_name ORDER BY product_name
        """)
    if not rows:
        await q.message.answer("Não há produtos cadastrados para excluir.",reply_markup=menu())
    else:
        options=[{"name":r["product_name"]} for r in rows]
        await state.update_data(delete_product_options=options)
        buttons=[(f"🗑️ {r['product_name']} · {r['variations']} var. · {r['units']} un.",f"delprod:{i}") for i,r in enumerate(rows[:80])]
        buttons.append(("Cancelar","home"))
        await q.message.answer("🗑️ EXCLUIR PRODUTO\n\nEscolha o produto. A exclusão remove todas as cores, tamanhos e quantidades desse produto.",reply_markup=keyboard(buttons))
    await q.answer()

async def delete_product_confirm(q,state,index):
    data=await state.get_data()
    options=data.get("delete_product_options",[])
    if index<0 or index>=len(options):
        await q.answer("Produto não encontrado. Abra a opção novamente.",show_alert=True); return
    name=options[index]["name"]
    p=await db()
    async with p.acquire() as c:
        row=await c.fetchrow("""
            SELECT COUNT(*) AS variations,COALESCE(SUM(quantity),0) AS units
            FROM variants WHERE product_name=$1
        """,name)
    await state.update_data(delete_product_name=name)
    await q.message.answer(
        f"⚠️ Confirma excluir *{name}*?\n\n"
        f"Serão removidas {row['variations']} variação(ões) e {row['units']} unidade(s) do estoque. "
        "O histórico de movimentações dessas variações também será apagado.\n\n"
        "Essa ação não pode ser desfeita.",
        reply_markup=keyboard([("✅ Sim, excluir produto","delprodyes"),("❌ Não, cancelar","categories")])
    )
    await q.answer()

async def delete_product_apply(q,state):
    data=await state.get_data()
    name=data.get("delete_product_name")
    if not name:
        await q.answer("Seleção expirada. Inicie novamente.",show_alert=True); return
    p=await db()
    async with p.acquire() as c:
        async with c.transaction():
            rows=await c.fetch("SELECT id FROM variants WHERE product_name=$1 FOR UPDATE",name)
            if not rows:
                await state.clear()
                await q.message.answer("Esse produto não existe mais.",reply_markup=menu()); await q.answer(); return
            ids=[r["id"] for r in rows]
            await c.execute("DELETE FROM movements WHERE variant_id=ANY($1::bigint[])",ids)
            await c.execute("DELETE FROM variants WHERE product_name=$1",name)
    await state.clear()
    await q.message.answer(f"✅ Produto *{name}* e suas {len(ids)} variação(ões) foram excluídos do estoque.",reply_markup=keyboard([("🗑️ Excluir outro produto","delprodbegin"),("⬅️ Menu","home")]))
    await q.answer("Produto excluído.")

async def show_categories(t):
    p=await db()
    async with p.acquire() as c: rows=await c.fetch("SELECT name FROM categories ORDER BY name")
    await t.answer("🏷️ CATEGORIAS\n"+("\n".join("• "+r["name"] for r in rows) if rows else "Nenhuma categoria cadastrada."),reply_markup=keyboard([("➕ Nova categoria","catadd"),("🗂️ Organizar produtos","orgbegin"),("📝 Editar categoria","editcatbegin"),("🗑️ Excluir categoria","delcatbegin"),("🗑️ Excluir produto","delprodbegin"),("⬅️ Menu","home")]))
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
async def quick_begin(q,state):
    await state.clear()
    await state.set_state(Q.name)
    await q.message.answer("Digite o nome do produto já cadastrado ou o nome da categoria. Vou localizar o custo e a venda automaticamente.")
    await q.answer()

async def quick_name(m,state):
    term=m.text.strip()
    p=await db()
    async with p.acquire() as c:
        rows=await c.fetch("SELECT v.product_name,v.category_id,cat.name AS category,MIN(v.cost) AS min_cost,MAX(v.cost) AS max_cost,MIN(v.price) AS min_price,MAX(v.price) AS max_price FROM variants v LEFT JOIN categories cat ON cat.id=v.category_id WHERE lower(v.product_name)=lower($1) OR lower(cat.name)=lower($1) GROUP BY v.product_name,v.category_id,cat.name ORDER BY v.product_name",term)
    if not rows:
        await m.answer("Não encontrei esse produto nem uma categoria com produtos cadastrados. Confira o nome ou use o cadastro completo para um produto novo.")
        return
    opts=[{"product_name":r["product_name"],"category_id":r["category_id"],"category":r["category"],"min_cost":str(r["min_cost"]),"max_cost":str(r["max_cost"]),"min_price":str(r["min_price"]),"max_price":str(r["max_price"])} for r in rows]
    await state.update_data(quick_options=opts)
    if len(opts)>1:
        await m.answer("Encontrei mais de um produto. Escolha qual deseja cadastrar:",reply_markup=keyboard([(x["product_name"],f"qpick:{i}") for i,x in enumerate(opts)]+[("Cancelar","qcancel")]))
        return
    await quick_select(m,state,opts[0])

async def quick_select(m,state,item):
    await state.update_data(quick_product=item["product_name"],quick_category_id=item["category_id"],quick_cost=item["min_cost"],quick_price=item["min_price"])
    await state.set_state(Q.color)
    note=f"Custo salvo: {money(item['min_cost'])}\nVenda salva: {money(item['min_price'])}"
    if item["min_cost"]!=item["max_cost"] or item["min_price"]!=item["max_price"]:
        note+="\nAtenção: existem variações com valores diferentes. Confira os valores na confirmação."
    await m.answer(f"Produto identificado: {item['product_name']}\nCategoria: {item['category'] or 'Sem categoria'}\n\n{note}\n\nInforme a cor da nova variação:")

async def quick_color(m,state):
    await state.update_data(quick_color=m.text.strip()[:40])
    await state.set_state(Q.size)
    await m.answer("Qual é o tamanho? (P, M, G, GG ou Único)")

async def quick_size(m,state):
    await state.update_data(quick_size=m.text.strip()[:20].upper())
    await state.set_state(Q.qty)
    await m.answer("Qual é a quantidade que está entrando no estoque?")

async def quick_qty(m,state):
    try:
        qty=int(m.text.strip())
        if qty<0: raise ValueError()
    except Exception:
        await m.answer("Digite uma quantidade inteira igual ou maior que zero.")
        return
    await state.update_data(quick_qty=qty)
    d=await state.get_data()
    await m.answer(f"Confirme os valores já cadastrados para {d['quick_product']}:\n\nCusto: {money(d['quick_cost'])}\nVenda: {money(d['quick_price'])}\n\nEsses valores continuam corretos?",reply_markup=keyboard([("Sim, manter valores","qprices:ok"),("Alterar valores","qprices:change"),("Cancelar","qcancel")]))

async def quick_cost(m,state):
    try:
        value=parse_money(m.text)
        if value<0: raise ValueError()
    except Exception:
        await m.answer("Custo inválido. Exemplo: 55,00")
        return
    await state.update_data(quick_cost=str(value))
    await state.set_state(Q.price)
    await m.answer("Informe o novo preço de venda:")

async def quick_price(m,state):
    try:
        value=parse_money(m.text)
        if value<0: raise ValueError()
    except Exception:
        await m.answer("Preço inválido. Exemplo: 89,90")
        return
    await state.update_data(quick_price=str(value))
    await quick_preview(m,state)

async def quick_preview(m,state):
    d=await state.get_data()
    await state.set_state(Q.preview)
    await m.answer(f"PRÉVIA DA NOVA VARIAÇÃO\n\nProduto: {d['quick_product']}\nCor: {d['quick_color']}\nTamanho: {d['quick_size']}\nQuantidade: {d['quick_qty']}\nCusto: {money(d['quick_cost'])}\nVenda: {money(d['quick_price'])}\n\nConfirma o cadastro?",reply_markup=keyboard([("Confirmar cadastro","qsave"),("Cancelar","qcancel")]))

async def quick_save(q,state):
    d=await state.get_data()
    p=await db()
    try:
        async with p.acquire() as c:
            async with c.transaction():
                r=await c.fetchrow("INSERT INTO variants(category_id,product_name,size,color,quantity,cost,price) VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT(product_name,size,color) DO NOTHING RETURNING *",d["quick_category_id"],d["quick_product"],d["quick_size"],d["quick_color"],d["quick_qty"],Decimal(d["quick_cost"]),Decimal(d["quick_price"]))
                if r and d["quick_qty"]:
                    await c.execute("INSERT INTO movements(variant_id,kind,quantity,note) VALUES($1,'ENTRADA',$2,'Cadastro rápido de variação')",r["id"],d["quick_qty"])
    except Exception:
        logging.exception("Falha no cadastro rápido.")
        await q.message.answer("Não consegui salvar essa variação. Tente novamente.")
        await q.answer()
        return
    await state.clear()
    if not r:
        await q.message.answer("Essa combinação já está cadastrada. Use Entrada / saída para atualizar a quantidade.",reply_markup=menu())
    else:
        await q.message.answer(f"Nova variação cadastrada!\n{r['product_name']} | {r['color']} | {r['size']}\nCódigo: {r['code']}\nQuantidade: {r['quantity']}\nCusto: {money(r['cost'])} | Venda: {money(r['price'])}",reply_markup=menu())
        await alert(q.bot,r)
    await q.answer()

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
    elif d=="quick":await quick_begin(q,state)
    elif d.startswith("qpick:"):
        data=await state.get_data()
        opts=data.get("quick_options",[])
        try: item=opts[int(d.split(":")[1])]
        except (ValueError,IndexError): item=None
        if item: await quick_select(q.message,state,item)
        else: await q.message.answer("Opção inválida. Inicie novamente.")
        await q.answer()
    elif d=="qprices:ok":await quick_preview(q.message,state);await q.answer()
    elif d=="qprices:change":
        await state.set_state(Q.cost)
        await q.message.answer("Informe o novo custo unitário:")
        await q.answer()
    elif d=="qsave":await quick_save(q,state)
    elif d=="qcancel":
        await state.clear()
        await q.message.answer("Cadastro rápido cancelado. Nada foi salvo.",reply_markup=menu())
        await q.answer()
    elif d=="batch":await batch_begin(q,state)
    elif d.startswith("batchcat:"):
        value=d.split(":",1)[1]
        try: await batch_choose_category(q,state,0 if value=="auto" else int(value))
        except (ValueError,IndexError): await q.answer("Categoria inválida.",show_alert=True)
    elif d=="photohelp":await photo_help(q,state)
    elif d=="batchcats:create":
        data=await state.get_data()
        await state.update_data(batch_create_categories=True)
        await finalize_batch_preview(q.message,state,data.get("batch_items",[]),data)
        await q.answer("Categorias serão criadas ao confirmar o cadastro.")
    elif d=="batchcats:skip":
        data=await state.get_data()
        items=data.get("batch_items",[])
        for item in items: item["category"]=None
        await state.update_data(batch_items=items,batch_create_categories=False)
        await finalize_batch_preview(q.message,state,items,data)
        await q.answer("Continuando sem criar categorias.")
    elif d=="batchsave":await batch_save(q,state)
    elif d=="batchcancel":await batch_cancel(q,state)
    elif d.startswith("cat:"):
        await state.update_data(category_id=int(d.split(":")[1]) or None);await state.set_state(P.name);await q.message.answer("Nome do produto:");await q.answer()
    elif d=="catadd":await cat_begin(q,state)
    elif d=="stock":await state.clear();await show_stock(q.message);await q.answer()
    elif d.startswith("stockcat:"):
        try: await stock_category(q,state,int(d.split(":")[1]))
        except (ValueError,IndexError): await q.answer("Categoria inválida.",show_alert=True)
    elif d.startswith("stockprod:"):
        try: await stock_product(q,state,int(d.split(":")[1]))
        except (ValueError,IndexError): await q.answer("Produto inválido.",show_alert=True)
    elif d=="move":await move_begin(q,state)
    elif d.startswith("kind:"):
        await state.update_data(kind=d.split(":")[1]);await state.set_state(M.qty);await q.message.answer("Quantidade:");await q.answer()
    elif d=="orgbegin":await organize_begin(q,state)
    elif d.startswith("orgcat:"):
        try: await organize_choose_category(q,state,int(d.split(":")[1]))
        except (ValueError,IndexError): await q.answer("Categoria inválida.",show_alert=True)
    elif d.startswith("orgpick:"):
        try: await organize_move_product(q,state,int(d.split(":")[1]))
        except (ValueError,IndexError): await q.answer("Produto inválido.",show_alert=True)
    elif d=="editbegin":await edit_product_begin(q,state)
    elif d.startswith("editvar:"):
        try: await edit_product_fields(q,state,int(d.split(":")[1]))
        except (ValueError,IndexError): await q.answer("Variação inválida.",show_alert=True)
    elif d.startswith("editfield:"):await edit_product_field_prompt(q,state,d.split(":",1)[1])
    elif d=="editsave":await edit_product_save(q,state)
    elif d=="editcancel":
        await state.clear()
        await q.message.answer("Edição cancelada. Nenhum dado foi alterado.",reply_markup=menu())
        await q.answer()
    elif d=="editcatbegin":await edit_category_begin(q,state)
    elif d=="delcatbegin":await delete_category_begin(q,state)
    elif d.startswith("delcat:"):
        try: await delete_category_confirm(q,int(d.split(":")[1]))
        except (ValueError,IndexError): await q.answer("Categoria inválida.",show_alert=True)
    elif d.startswith("delcatyes:"):
        try: await delete_category_apply(q,int(d.split(":")[1]))
        except (ValueError,IndexError): await q.answer("Categoria inválida.",show_alert=True)
    elif d=="delprodbegin":await delete_product_begin(q,state)
    elif d.startswith("delprod:"):
        try: await delete_product_confirm(q,state,int(d.split(":")[1]))
        except (ValueError,IndexError): await q.answer("Produto inválido.",show_alert=True)
    elif d=="delprodyes":await delete_product_apply(q,state)
    elif d.startswith("editcat:"):
        try: await edit_category_select(q,state,int(d.split(":")[1]))
        except (ValueError,IndexError): await q.answer("Categoria inválida.",show_alert=True)
    elif d=="categories":await show_categories(q.message);await q.answer()
    elif d=="reports":await show_reports(q.message);await q.answer()
    elif d=="history":await show_history(q.message);await q.answer()
    else:await q.answer()
async def main():
    if not TOKEN:raise RuntimeError("Configure BOT_TOKEN no Railway.")
    if not DB_URL:raise RuntimeError("Configure DATABASE_URL no Railway.")
    await setup()
    try:
        await export_stock()
    except Exception:
        logging.exception("Falha na sincronizacao inicial com o TDH Painel; o bot continuara funcionando.")
    bot=Bot(TOKEN,default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
    dp=Dispatcher(storage=MemoryStorage())
    dp.message.register(start,CommandStart());dp.message.register(cancel,Command("cancelar"));dp.message.register(search,Command("buscar"))
    dp.message.register(batch_price_cost,B.price_cost);dp.message.register(batch_price_sale,B.price_sale);dp.message.register(cat_save,C.name);dp.message.register(edit_product_search,E.search);dp.message.register(edit_product_value,E.value);dp.message.register(edit_category_save,E.category_name);dp.message.register(quick_name,Q.name);dp.message.register(quick_color,Q.color);dp.message.register(quick_size,Q.size);dp.message.register(quick_qty,Q.qty);dp.message.register(quick_cost,Q.cost);dp.message.register(quick_price,Q.price);dp.message.register(photo_batch,lambda m: bool(m.photo));dp.message.register(batch_text,B.text);dp.message.register(p_name,P.name);dp.message.register(p_size,P.size);dp.message.register(p_color,P.color);dp.message.register(p_qty,P.qty);dp.message.register(p_cost,P.cost);dp.message.register(p_price,P.price)
    dp.message.register(move_code,M.code);dp.message.register(move_qty,M.qty);dp.message.register(move_note,M.note);dp.callback_query.register(callbacks)
    logging.info("TDH Estoque iniciado.");await dp.start_polling(bot)
if __name__=="__main__":asyncio.run(main())
