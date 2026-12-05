"""
Телеграм-бот «Курсы»: доллар в гривнах, Биткоин и Грам в долларах.
Запускается по расписанию (GitHub Actions каждые 5 минут):
  1) читает новые сообщения боту и меняет цели;
  2) загружает цены;
  3) если цена дошла до цели — пишет вам в Telegram.
Ботом могут пользоваться несколько человек: вход по паролю (/start пароль),
у каждого свои цели. Состояние хранится в state.enc в зашифрованном виде
(ключ — токен бота из Secrets), поэтому в открытом репозитории его не прочитать.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
PASSWORD = os.environ.get("BOT_PASSWORD", "").strip()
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
    "usd": "usd", "доллар": "usd", "долар": "usd", "дол": "usd", "$": "usd", "бакс": "usd",
    "btc": "btc", "биткоин": "btc", "биток": "btc", "бит": "btc", "bitcoin": "btc", "біткоїн": "btc",
    "gram": "gram", "грам": "gram", "грамм": "gram", "ton": "gram", "тон": "gram", "toncoin": "gram",
}
HELP = (
    "Я слежу за ценами и пишу, когда цена дойдёт до вашей цели.\n\n"
    "Команды (можно без /):\n"
    "• btc выше 105000\n"
    "• доллар ниже 44.5\n"
    "• грам выше 1,2\n"
    "• цены — текущие цены\n"
    "• цели — что я отслеживаю\n"
    "• сброс btc — убрать цели биткоина\n"
    "• сброс — убрать все цели\n"
    "• выйти — отключиться от бота\n\n"
    "Доллар — в гривнах (продажа ПриватБанка), Биткоин и Грам — в долларах.\n"
    "Проверяю примерно каждые 5–15 минут, на сообщения отвечаю с той же задержкой."
)


# ---------- сеть ----------
def http_json(url, data=None, timeout=20):
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, headers={"User-Agent": "kursy-bot"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def tg(method, **params):
    return http_json(f"https://api.telegram.org/bot{TOKEN}/{method}", params)


def send(chat_id, text):
    try:
        tg("sendMessage", chat_id=chat_id, text=text)
    except Exception as e:
        print("sendMessage error:", e, file=sys.stderr)


# ---------- цены ----------
def fetch_prices():
    q = {}
    # Binance (data-api.binance.vision доступен и с серверов в США), запасной — CoinGecko
    try:
        syms = urllib.parse.quote('["BTCUSDT","GRAMUSDT"]')
        for t in http_json(f"https://data-api.binance.vision/api/v3/ticker/24hr?symbols={syms}"):
            key = "btc" if t["symbol"] == "BTCUSDT" else "gram"
            q[key] = {"price": float(t["lastPrice"]), "change": float(t["priceChangePercent"])}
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
        pb = http_json("https://api.privatbank.ua/p24api/pubinfo?exchange&coursid=11")
        usd = next(x for x in pb if x["ccy"] == "USD")
        q["usd"] = {"price": float(usd["sale"]), "change": None}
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
    s = f"{v:,.{d}f}".replace(",", " ").replace(".", ",")
    return s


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
        tail = "" if ch is None else f"  ({'+' if ch >= 0 else ''}{ch:.2f}% за сутки)".replace(".", ",")
        lines.append(f"{a['title']}: {price_str(k, q[k]['price'])}{tail}")
    return "\n".join(lines)


def targets_text(state):
    lines = []
    for k, a in ASSETS.items():
        t = state["targets"].get(k, {})
        parts = []
        if t.get("above") is not None:
            parts.append(f"выше {price_str(k, t['above'])}")
        if t.get("below") is not None:
            parts.append(f"ниже {price_str(k, t['below'])}")
        if parts:
            lines.append(f"🔔 {a['title']}: " + " или ".join(parts))
    return "\n".join(lines) if lines else "Целей нет. Например: btc выше 105000"


# ---------- команды ----------
CMD_RE = re.compile(r"^(\S+)\s*(выше|ниже|больше|меньше|>|<|above|below)\s*([\d\s.,]+)$")


def parse_number(s):
    s = s.replace(" ", "").replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def handle(text, state, q):
    """Возвращает ответ на сообщение пользователя."""
    t = text.strip().lower().lstrip("/")
    t = re.sub(r"@\w+", "", t).strip()

    if t in ("start", "help", "помощь", "старт"):
        return HELP + "\n\n" + prices_text(q)
    if t in ("цены", "курс", "курсы", "prices", "price"):
        return prices_text(q)
    if t in ("цели", "targets", "список"):
        return targets_text(state)
    if t.startswith(("сброс", "удалить", "reset", "clear")):
        rest = t.split(maxsplit=1)[1] if " " in t else ""
        if not rest:
            state["targets"] = {}
            return "Все цели удалены."
        key = ALIASES.get(rest.strip())
        if not key:
            return "Не понял, что сбросить. Пример: сброс btc"
        state["targets"].pop(key, None)
        return f"Цели для «{ASSETS[key]['title']}» удалены."

    m = CMD_RE.match(t)
    if m:
        key = ALIASES.get(m.group(1))
        val = parse_number(m.group(3))
        if not key:
            return "Не знаю такой актив. Можно: доллар, btc, грам."
        if val is None or val <= 0:
            return "Не понял число. Пример: btc выше 105000"
        direction = "above" if m.group(2) in ("выше", "больше", ">", "above") else "below"
        state["targets"].setdefault(key, {})[direction] = val
        now = ""
        if key in q:
            now = f"\nСейчас: {price_str(key, q[key]['price'])}"
        word = "поднимется выше" if direction == "above" else "опустится ниже"
        return f"✅ Напишу, когда {ASSETS[key]['title'].lower()} {word} {price_str(key, val)}.{now}"

    return "Не понял 🙂\n\n" + HELP


def check_alerts(state, q):
    msgs = []
    for k, t in state["targets"].items():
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
    state["targets"] = {k: v for k, v in state["targets"].items()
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


# ---------- запуск ----------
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
    return s


def save_state(state):
    data = json.dumps(state, ensure_ascii=False, sort_keys=True).encode()
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write(encrypt(data) + "\n")
    if os.path.exists(OLD_STATE_FILE):
        os.remove(OLD_STATE_FILE)


def login(text, chat, msg_id, state):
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
        state["users"][key] = {"targets": {}}
        state["tries"].pop(key, None)
        return "🔓 Пароль верный, добро пожаловать!\n\n" + HELP
    state["tries"][key] = tries + 1
    left = MAX_TRIES - tries - 1
    return f"❌ Неверный пароль. Осталось попыток: {left}" if left else "⛔ Слишком много попыток."


def main():
    if not TOKEN:
        sys.exit("Нет TELEGRAM_TOKEN — добавьте его в Secrets репозитория.")
    if not PASSWORD:
        print("BOT_PASSWORD не задан — новые пользователи не смогут войти", file=sys.stderr)
    state = load_state()
    before = json.dumps(state, sort_keys=True)
    q = fetch_prices()

    # 1) новые сообщения
    try:
        print("Бот: @" + tg("getMe")["result"]["username"])
    except Exception as e:
        print("getMe error:", e, file=sys.stderr)
    upd = tg("getUpdates", offset=state["offset"], timeout=0).get("result", [])
    print("Новых сообщений:", len(upd))
    for u in upd:
        state["offset"] = u["update_id"] + 1
        msg = u.get("message")
        if not msg or "text" not in msg or msg["chat"].get("type") != "private":
            continue
        chat = msg["chat"]["id"]
        user = state["users"].get(str(chat))
        if user is None:
            reply = login(msg["text"], chat, msg["message_id"], state)
        elif msg["text"].strip().lower().lstrip("/") in ("выйти", "stop", "выход"):
            state["users"].pop(str(chat), None)
            reply = "Вы отключились. Чтобы вернуться: /start пароль"
        else:
            reply = handle(msg["text"], user, q)
        if reply:
            send(chat, reply)

    # 2) проверка целей у каждого пользователя
    for chat, user in state["users"].items():
        for m in check_alerts(user, q):
            send(int(chat), m)

    if json.dumps(state, sort_keys=True) != before or os.path.exists(OLD_STATE_FILE):
        save_state(state)
    print(time.strftime("%H:%M:%S"), f"users={len(state['users'])}", prices_text(q).replace("\n", " | "))


if __name__ == "__main__":
    main()
