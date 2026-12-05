"""
Телеграм-бот «Курсы»: доллар в гривнах, Биткоин и Грам в долларах.

Запускается на GitHub Actions. Каждый запуск живёт ~9 минут и всё это время
слушает Telegram (long polling), поэтому отвечает сразу. Пока идёт один запуск,
следующий по расписанию ждёт в очереди и стартует, как только этот закончится.
Цены проверяются раз в минуту; если цена дошла до цели — бот пишет в Telegram.

Ботом могут пользоваться несколько человек: вход по паролю (/start пароль),
у каждого свои цели. Состояние хранится в state.enc в зашифрованном виде
(ключ — токен бота из Secrets), поэтому в открытом репозитории его не прочитать.
"""
import base64
import hashlib
import hmac
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
PASSWORD = os.environ.get("BOT_PASSWORD", "").strip()
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "540"))  # сколько живёт один запуск
PRICE_EVERY = 60  # как часто обновлять цены и проверять цели, сек
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.enc")
OLD_STATE_FILE = os.path.join(HERE, "state.json")
MAX_TRIES = 5  # неверных паролей до блокировки чата

ASSETS = {
    "usd": {"title": "Доллар", "unit": "₴"},
    "btc": {"title": "Биткоин", "unit": "$"},
    "gram": {"title": "Грам", "unit": "$"},
}
ALIASES = {
    "usd": "usd", "доллар": "usd", "долар": "usd", "дол": "usd", "$": "usd", "бакс": "usd", "долларов": "usd",
    "btc": "btc", "биткоин": "btc", "биток": "btc", "бит": "btc", "bitcoin": "btc", "біткоїн": "btc", "битка": "btc",
    "gram": "gram", "грам": "gram", "грамм": "gram", "ton": "gram", "тон": "gram", "toncoin": "gram",
}
UP_WORDS = ("выше", "больше", ">", "above", "вверх", "поднимется")
DOWN_WORDS = ("ниже", "меньше", "<", "below", "вниз", "упадёт", "упадет")

HELP = (
    "Я слежу за ценами и пишу, когда цена дойдёт до вашей цели.\n\n"
    "Как поставить цель:\n"
    "• btc выше 105000\n"
    "• доллар ниже 44,5\n"
    "• грам 1,2\n"
    "• или просто число: 42000 — пойму, что это биткоин,\n"
    "  и сам решу, ждать роста или падения\n\n"
    "Другие команды:\n"
    "• рынок — все курсы прямо сейчас\n"
    "• цены — доллар, биткоин и грам\n"
    "• цели — что я отслеживаю\n"
    "• сброс btc — убрать цели биткоина, сброс — все цели\n"
    "• выйти — отключиться от бота\n\n"
    "Доллар — в гривнах (продажа ПриватБанка), Биткоин и Грам — в долларах."
)

COMMANDS = (
    "📋 Команды бота\n\n"
    "Курсы:\n"
    "• рынок — все курсы прямо сейчас (валюты и крипта)\n"
    "• цены — доллар, биткоин и грам\n\n"
    "Оповещения о цене:\n"
    "• btc выше 105000 — написать, когда биткоин поднимется до цены\n"
    "• доллар ниже 44,5 — написать, когда доллар опустится до цены\n"
    "• грам 1,2 — сам пойму, ждать роста или падения\n"
    "• 42000 — просто число: пойму, что это биткоин\n"
    "• цели — что я сейчас отслеживаю\n"
    "• сброс btc — убрать цели биткоина\n"
    "• сброс — убрать все цели\n\n"
    "Другое:\n"
    "• команды — этот список\n"
    "• выйти — отключиться от бота\n\n"
    "Названия: доллар / usd, биткоин / btc, грам / ton. "
    "Вместо «выше» и «ниже» можно писать > и <."
)
OWNER_COMMANDS = (
    "\n\nТолько для вас (владельца):\n"
    "• пользователи — кто пользуется ботом"
)


# ---------- сеть ----------
def http_json(url, data=None, timeout=20):
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, headers={"User-Agent": "kursy-bot"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def tg(method, timeout=20, **params):
    return http_json(f"https://api.telegram.org/bot{TOKEN}/{method}", params, timeout=timeout)


def send(chat_id, text):
    try:
        tg("sendMessage", chat_id=chat_id, text=text)
    except Exception as e:
        print("sendMessage error:", e, file=sys.stderr)


# ---------- цены ----------
def binance(symbols):
    syms = urllib.parse.quote(json.dumps(symbols, separators=(",", ":")))
    return {t["symbol"]: t for t in
            http_json(f"https://data-api.binance.vision/api/v3/ticker/24hr?symbols={syms}")}


def privat():
    return {x["ccy"]: x for x in http_json("https://api.privatbank.ua/p24api/pubinfo?exchange&coursid=11")}


def fetch_prices():
    q = {}
    # Binance (data-api.binance.vision доступен и с серверов в США), запасной — CoinGecko
    try:
        b = binance(["BTCUSDT", "GRAMUSDT"])
        for sym, key in (("BTCUSDT", "btc"), ("GRAMUSDT", "gram")):
            if sym in b:
                q[key] = {"price": float(b[sym]["lastPrice"]), "change": float(b[sym]["priceChangePercent"])}
    except Exception as e:
        print("binance error:", e, file=sys.stderr)
    if "btc" not in q or "gram" not in q:
        try:
            cg = http_json("https://api.coingecko.com/api/v3/simple/price"
                           "?ids=bitcoin,the-open-network&vs_currencies=usd&include_24hr_change=true")
            q.setdefault("btc", {"price": cg["bitcoin"]["usd"], "change": cg["bitcoin"].get("usd_24h_change")})
            g = cg["the-open-network"]
            q.setdefault("gram", {"price": g["usd"], "change": g.get("usd_24h_change")})
        except Exception as e:
            print("coingecko error:", e, file=sys.stderr)
    try:
        q["usd"] = {"price": float(privat()["USD"]["sale"]), "change": None}
    except Exception as e:
        print("privatbank error:", e, file=sys.stderr)
        try:
            fx = http_json("https://open.er-api.com/v6/latest/USD")
            q["usd"] = {"price": float(fx["rates"]["UAH"]), "change": None}
        except Exception as e2:
            print("er-api error:", e2, file=sys.stderr)
    return q


# ---------- форматирование ----------
def fmt(v):
    d = 0 if v >= 1000 else 2 if v >= 10 else 3 if v >= 1 else 4
    return f"{v:,.{d}f}".replace(",", " ").replace(".", ",")


def pct(ch):
    if ch is None:
        return ""
    arrow = "▲" if ch >= 0 else "▼"
    return f"{arrow} {'+' if ch >= 0 else ''}{ch:.2f}%".replace(".", ",")


def price_str(key, v):
    u = ASSETS[key]["unit"]
    return f"${fmt(v)}" if u == "$" else f"{fmt(v)} {u}"


def prices_text(q):
    lines = []
    for k, a in ASSETS.items():
        if k not in q:
            lines.append(f"{a['title']}: нет данных")
            continue
        ch = q[k].get("change")
        tail = "" if ch is None else f"  {pct(ch)} за сутки"
        lines.append(f"{a['title']}: {price_str(k, q[k]['price'])}{tail}")
    return "\n".join(lines)


def kyiv_time():
    try:
        from zoneinfo import ZoneInfo
        from datetime import datetime
        return datetime.now(ZoneInfo("Europe/Kyiv")).strftime("%H:%M") + " (Киев)"
    except Exception:
        return time.strftime("%H:%M UTC", time.gmtime())


def market_text():
    """Все курсы прямо сейчас: валюты ПриватБанка и основная крипта с Binance."""
    lines = [f"📊 Рынок на {kyiv_time()}", ""]
    try:
        pb = privat()
        for ccy, icon, name in (("USD", "💵", "Доллар"), ("EUR", "💶", "Евро")):
            if ccy in pb:
                lines.append(f"{icon} {name}: покупка {fmt(float(pb[ccy]['buy']))} · "
                             f"продажа {fmt(float(pb[ccy]['sale']))} ₴")
        lines.append("   (безнал, ПриватБанк)")
    except Exception as e:
        print("privatbank error:", e, file=sys.stderr)
        lines.append("💵 Валюты: ПриватБанк сейчас не отвечает")
    lines.append("")
    coins = (("BTCUSDT", "Биткоин"), ("ETHUSDT", "Эфир"), ("BNBUSDT", "BNB"),
             ("SOLUSDT", "Solana"), ("XRPUSDT", "XRP"), ("GRAMUSDT", "Грам"))
    try:
        b = binance([s for s, _ in coins])
        for sym, name in coins:
            if sym in b:
                p = float(b[sym]["lastPrice"])
                lines.append(f"{name}: ${fmt(p)}  {pct(float(b[sym]['priceChangePercent']))}")
        lines.append("   (Binance, изменение за сутки)")
    except Exception as e:
        print("binance error:", e, file=sys.stderr)
        lines.append("Крипта: Binance сейчас не отвечает")
    return "\n".join(lines)


def targets_text(user):
    lines = []
    for k, a in ASSETS.items():
        t = user["targets"].get(k, {})
        parts = []
        if t.get("above") is not None:
            parts.append(f"выше {price_str(k, t['above'])}")
        if t.get("below") is not None:
            parts.append(f"ниже {price_str(k, t['below'])}")
        if parts:
            lines.append(f"🔔 {a['title']}: " + " или ".join(parts))
    return "\n".join(lines) if lines else "Целей нет. Например: btc выше 105000"


# ---------- команды ----------
NUM_RE = re.compile(r"\d[\d  ]*(?:[.,]\d+)?")


def parse_number(s):
    s = s.replace(" ", "").replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def guess_asset(val, q):
    """Число без названия: выбираем актив, чья цена ближе всего по порядку величины."""
    best, dist = None, None
    for k, v in q.items():
        if k in ASSETS and v["price"] > 0:
            d = abs(math.log(val / v["price"]))
            if dist is None or d < dist:
                best, dist = k, d
    return best


def set_target(user, q, text):
    """Пробует понять цель из свободного текста. None — если в тексте нет числа."""
    m = NUM_RE.search(text)
    if not m:
        return None
    val = parse_number(m.group(0))
    if val is None or val <= 0:
        return "Не понял число. Пример: btc выше 105000"
    words = re.findall(r"[\w$<>]+", text.replace(m.group(0), " "))
    key = next((ALIASES[w] for w in words if w in ALIASES), None)
    direction = None
    if any(w in UP_WORDS for w in words) or ">" in text:
        direction = "above"
    elif any(w in DOWN_WORDS for w in words) or "<" in text:
        direction = "below"

    guessed = False
    if key is None:
        key = guess_asset(val, q)
        guessed = True
        if key is None:
            return "Сейчас не могу получить цены, попробуйте через минуту."
    title = ASSETS[key]["title"]
    now = q.get(key, {}).get("price")

    if direction is None:
        if now is None:
            return f"Уточните: «{title.lower()} выше {fmt(val)}» или «{title.lower()} ниже {fmt(val)}»."
        direction = "above" if val > now else "below"

    note = f" (понял как {title.lower()})" if guessed else ""
    now_line = f"\nСейчас: {price_str(key, now)}" if now is not None else ""

    # Цель уже достигнута — сразу говорим, а не ставим
    if now is not None and ((direction == "above" and now >= val) or (direction == "below" and now <= val)):
        word = "выше" if direction == "above" else "ниже"
        return (f"✅ Уже да{note}: {title.lower()} сейчас {price_str(key, now)} — это {word} "
                f"{price_str(key, val)}.\nЦель не ставлю. Если нужно следить за другой ценой — напишите её.")

    t = user["targets"].setdefault(key, {})
    word = "поднимется выше" if direction == "above" else "опустится ниже"
    if t.get(direction) == val:
        return f"👌 Уже слежу{note}: напишу, когда {title.lower()} {word} {price_str(key, val)}.{now_line}"
    t[direction] = val
    return f"✅ Слежу{note}! Напишу, когда {title.lower()} {word} {price_str(key, val)}.{now_line}"


def handle(text, user, q):
    """Возвращает ответ на сообщение вошедшего пользователя."""
    t = text.strip().lower().lstrip("/")
    t = re.sub(r"@\w+", "", t).strip()

    if t in ("start", "старт"):
        return HELP + "\n\n" + prices_text(q)
    if t in ("команды", "команда", "помощь", "help", "commands"):
        return COMMANDS
    if t in ("рынок", "market", "все курсы", "все", "курсы валют", "биржа"):
        return market_text()
    if t in ("цены", "курс", "курсы", "prices", "price", "цена"):
        return prices_text(q)
    if t in ("цели", "targets", "список", "мои цели"):
        return targets_text(user)
    if t.startswith(("сброс", "удалить", "reset", "clear", "отмена")):
        rest = t.split(maxsplit=1)[1] if " " in t else ""
        if not rest:
            user["targets"] = {}
            return "Все цели удалены."
        key = ALIASES.get(rest.strip())
        if not key:
            return "Не понял, что сбросить. Пример: сброс btc"
        user["targets"].pop(key, None)
        return f"Цели для «{ASSETS[key]['title']}» удалены."

    reply = set_target(user, q, t)
    if reply:
        return reply
    return "Не понял 🙂 Напишите «рынок», «цены» или цель, например: btc выше 105000.\nВсе команды: команды"


def check_alerts(user, q):
    msgs = []
    for k, t in user["targets"].items():
        if k not in q:
            continue
        p = q[k]["price"]
        title = ASSETS[k]["title"]
        if t.get("above") is not None and p >= t["above"]:
            msgs.append(f"🚀 {title} поднялся до {price_str(k, p)}\nВаша цель: выше {price_str(k, t['above'])}")
            t["above"] = None
        if t.get("below") is not None and p <= t["below"]:
            msgs.append(f"📉 {title} опустился до {price_str(k, p)}\nВаша цель: ниже {price_str(k, t['below'])}")
            t["below"] = None
    user["targets"] = {k: v for k, v in user["targets"].items()
                       if v.get("above") is not None or v.get("below") is not None}
    return msgs


# ---------- шифрование состояния ----------
def _keys():
    base = hashlib.sha256(("kursy-state:" + TOKEN).encode()).digest()
    return hashlib.sha256(base + b"enc").digest(), hashlib.sha256(base + b"mac").digest()


def _stream(key, nonce, n):
    out = bytearray()
    i = 0
    while len(out) < n:
        out += hashlib.sha256(key + nonce + i.to_bytes(8, "big")).digest()
        i += 1
    return bytes(out[:n])


def encrypt(data: bytes) -> str:
    ek, mk = _keys()
    nonce = os.urandom(16)
    ct = bytes(a ^ b for a, b in zip(data, _stream(ek, nonce, len(data))))
    tag = hmac.new(mk, nonce + ct, hashlib.sha256).digest()
    return base64.b64encode(nonce + tag + ct).decode()


def decrypt(text: str) -> bytes:
    ek, mk = _keys()
    raw = base64.b64decode(text)
    nonce, tag, ct = raw[:16], raw[16:48], raw[48:]
    if not hmac.compare_digest(tag, hmac.new(mk, nonce + ct, hashlib.sha256).digest()):
        raise ValueError("bad key")
    return bytes(a ^ b for a, b in zip(ct, _stream(ek, nonce, len(ct))))


# ---------- состояние ----------
def load_state():
    s = {}
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.loads(decrypt(f.read().strip()).decode())
    except FileNotFoundError:
        # перенос со старой версии (state.json, один владелец)
        try:
            with open(OLD_STATE_FILE, encoding="utf-8") as f:
                old = json.load(f)
            s = {"offset": old.get("offset", 0), "users": {}}
            if old.get("chat_id") is not None:
                s["users"][str(old["chat_id"])] = {"targets": old.get("targets", {})}
        except (OSError, ValueError):
            pass
    except ValueError:
        print("state.enc не расшифровался (сменился токен?) — начинаю заново", file=sys.stderr)
    s.setdefault("offset", 0)
    s.setdefault("users", {})
    s.setdefault("tries", {})
    # Владелец — тот, кто вошёл первым. Ему приходят уведомления о входах.
    if not s.get("owner") and s["users"]:
        s["owner"] = next(iter(s["users"]))
    s.setdefault("owner", None)
    return s


def save_state(state):
    data = json.dumps(state, ensure_ascii=False, sort_keys=True).encode()
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write(encrypt(data) + "\n")
    if os.path.exists(OLD_STATE_FILE):
        os.remove(OLD_STATE_FILE)
    # На GitHub сразу сохраняем в репозиторий, чтобы следующий запуск это увидел
    if os.environ.get("GITHUB_ACTIONS") == "true":
        def git(*a):
            return subprocess.run(["git", *a], cwd=HERE, capture_output=True, text=True)
        git("add", "-A", "state.enc")
        git("add", "-A", "state.json")
        if git("diff", "--cached", "--quiet").returncode != 0:
            git("commit", "-q", "-m", "Обновить цели")
            git("pull", "-q", "--rebase")  # если в репозиторий успели что-то залить
            r = git("push", "-q")
            if r.returncode != 0:
                print("git push error:", r.stderr.strip(), file=sys.stderr)


# ---------- вход ----------
def who(msg):
    """Имя человека для уведомлений владельцу: «Имя Фамилия (@ник)»."""
    f = msg.get("from", {})
    name = " ".join(x for x in (f.get("first_name"), f.get("last_name")) if x) or "Без имени"
    nick = f" (@{f['username']})" if f.get("username") else ""
    return f"{name}{nick}"


def tell_owner(state, chat, text):
    """Уведомление владельцу (если это не он сам)."""
    owner = state.get("owner")
    if owner and str(chat) != owner:
        send(int(owner), text)


def users_text(state):
    lines = [f"👥 Пользователи бота: {len(state['users'])}", ""]
    for key, u in state["users"].items():
        mark = " — вы" if key == state.get("owner") else ""
        joined = time.strftime("%d.%m.%Y", time.localtime(u["joined"])) if u.get("joined") else "давно"
        n = sum(1 for t in u.get("targets", {}).values() for v in t.values() if v is not None)
        lines.append(f"• {u.get('name', 'id ' + key)}{mark}\n   с {joined}, целей: {n}")
    blocked = [k for k, v in state["tries"].items() if v >= MAX_TRIES]
    if blocked:
        lines.append(f"\n⛔ Заблокировано за подбор пароля: {len(blocked)}")
    return "\n".join(lines)


def login(text, chat, msg_id, state, name="Без имени"):
    """Сообщение от незнакомого чата: проверяем пароль."""
    key = str(chat)
    tries = state["tries"].get(key, 0)
    if tries >= MAX_TRIES:
        return None  # заблокирован — молчим
    t = text.strip()
    if not t.lower().startswith("/start"):
        return "🔒 Это закрытый бот. Отправьте пароль: /start пароль"
    t = re.sub(r"^/start(@\w+)?", "", t, flags=re.I).strip()
    if not t:
        return "🔒 Это закрытый бот. Отправьте пароль: /start пароль"
    # убрать сообщение с паролем из чата
    try:
        tg("deleteMessage", chat_id=chat, message_id=msg_id)
    except Exception:
        pass
    if PASSWORD and hmac.compare_digest(t.encode(), PASSWORD.encode()):
        state["users"][key] = {"targets": {}, "name": name, "joined": int(time.time())}
        state["tries"].pop(key, None)
        if not state.get("owner"):
            state["owner"] = key
        tell_owner(state, chat, f"👤 В бота вошёл новый пользователь: {name}\nВсего пользователей: {len(state['users'])}")
        return "🔓 Пароль верный, добро пожаловать!\n\n" + HELP
    state["tries"][key] = tries + 1
    left = MAX_TRIES - tries - 1
    if left:
        tell_owner(state, chat, f"⚠️ {name} ввёл неверный пароль (попытка {tries + 1} из {MAX_TRIES})")
        return f"❌ Неверный пароль. Осталось попыток: {left}"
    tell_owner(state, chat, f"⛔ {name} заблокирован: {MAX_TRIES} неверных паролей подряд")
    return "⛔ Слишком много попыток."


# ---------- основной цикл ----------
def process_updates(state, q, poll):
    # long polling: Telegram держит запрос до poll секунд и отвечает, как только придёт сообщение
    upd = http_json(f"https://api.telegram.org/bot{TOKEN}/getUpdates",
                    {"offset": state["offset"], "timeout": poll, "allowed_updates": '["message"]'},
                    timeout=poll + 15).get("result", [])
    for u in upd:
        state["offset"] = u["update_id"] + 1
        msg = u.get("message")
        if not msg or "text" not in msg or msg["chat"].get("type") != "private":
            continue
        chat = msg["chat"]["id"]
        user = state["users"].get(str(chat))
        cmd = msg["text"].strip().lower().lstrip("/")
        if user is None:
            reply = login(msg["text"], chat, msg["message_id"], state, who(msg))
        elif cmd in ("выйти", "stop", "выход"):
            state["users"].pop(str(chat), None)
            tell_owner(state, chat, f"👋 {user.get('name', who(msg))} вышел из бота")
            reply = "Вы отключились. Чтобы вернуться: /start пароль"
        elif cmd in ("пользователи", "кто", "users") and str(chat) == state.get("owner"):
            reply = users_text(state)
        elif cmd in ("команды", "команда", "помощь", "help", "commands") and str(chat) == state.get("owner"):
            reply = COMMANDS + OWNER_COMMANDS
        else:
            user["name"] = who(msg)  # имя могло поменяться
            user.setdefault("joined", int(time.time()))
            try:
                tg("sendChatAction", chat_id=chat, action="typing")
            except Exception:
                pass
            reply = handle(msg["text"], user, q)
            # если цель уже достигнута — сообщим сразу
            for m in check_alerts(user, q):
                send(chat, m)
        if reply:
            send(chat, reply)
    return len(upd)


def main():
    if not TOKEN:
        sys.exit("Нет TELEGRAM_TOKEN — добавьте его в Secrets репозитория.")
    if not PASSWORD:
        print("BOT_PASSWORD не задан — новые пользователи не смогут войти", file=sys.stderr)
    start = time.time()
    state = load_state()
    saved = json.dumps(state, sort_keys=True)
    try:
        tg("deleteWebhook")  # long polling не работает, если у бота включён webhook
        print("Бот: @" + tg("getMe")["result"]["username"])
    except Exception as e:
        print("getMe error:", e, file=sys.stderr)

    q, last_prices, handled = {}, 0.0, 0
    while True:
        now = time.time()
        if now - last_prices >= PRICE_EVERY or not q:
            fresh = fetch_prices()
            if fresh:
                q.update(fresh)
            last_prices = now
            for chat, user in state["users"].items():
                for m in check_alerts(user, q):
                    send(int(chat), m)

        left = RUN_SECONDS - (time.time() - start)
        if left <= 1:
            break
        poll = int(min(50, left, PRICE_EVERY - (time.time() - last_prices) + 1))
        try:
            handled += process_updates(state, q, max(poll, 1))
        except Exception as e:
            print("getUpdates error:", e, file=sys.stderr)
            time.sleep(3)

        cur = json.dumps(state, sort_keys=True)
        if cur != saved or os.path.exists(OLD_STATE_FILE):
            save_state(state)
            saved = cur

    print(time.strftime("%H:%M:%S"), f"users={len(state['users'])} messages={handled}",
          prices_text(q).replace("\n", " | "))


if __name__ == "__main__":
    main()
