import datetime
import json
import os
import re
import sys
import threading
import time

from FunPayAPI import Account
from FunPayAPI import types as fp_types
from FunPayAPI.common.exceptions import RaiseError

CONFIG_FILE = "config.json"
TIMERS_FILE = "timers.json"
STATE_FILE = "state.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

DEFAULTS = {
    "golden_key": "",
    "lots": [],  # аренда: [{"name": str, "seconds": int}]
    "raise": {"enabled": False},
    "greeting": {"enabled": False,
                 "text": "Здравствуйте, {buyer}! Спасибо за заказ, сейчас всё подготовлю."},
    "autoreply": {"enabled": False, "rules": []},  # [{"keys": [..], "text": str}]
    "reviews": {
        "enabled": False,
        "max_age_days": 3,
        "texts": {
            "5": "Спасибо за отзыв, {buyer}! Рады, что всё понравилось. Будем рады видеть вас снова!",
            "4": "Спасибо за оценку, {buyer}! Будем рады видеть вас снова.",
            "3": "Спасибо за отзыв, {buyer}. Если что-то было не так, напишите нам, постараемся исправить.",
            "2": "{buyer}, спасибо за отзыв. Нам жаль, что остались недовольны. Напишите в чат, всё исправим.",
            "1": "{buyer}, спасибо за отзыв. Нам жаль, что остались недовольны. Напишите в чат, всё исправим.",
        },
    },
}

lock = threading.Lock()
config = {}
state = {"reviews_done": [], "greeted": [], "chat_last": {}}
timers = []   # [{"id","label","end","done","order"}]
status = {"text": "подключение...", "last_error": ""}
errors = {}   # модуль -> текст последней ошибки
log = []      # последние события
raise_info = {}  # id категории -> {"name","next","msg"}


# ---------- хранение ----------
def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def save_config():
    save_json(CONFIG_FILE, config)


def save_state():
    with lock:
        save_json(STATE_FILE, state)


def save_timers():
    with open(TIMERS_FILE, "w", encoding="utf-8") as f:
        json.dump(timers, f, ensure_ascii=False)


def load_config():
    loaded = load_json(CONFIG_FILE, {})
    for key, default in DEFAULTS.items():
        if isinstance(default, dict):
            merged = json.loads(json.dumps(default))
            if isinstance(loaded.get(key), dict):
                merged.update(loaded[key])
            config[key] = merged
        else:
            config[key] = loaded.get(key, default)


# ---------- утилиты ----------
def note(msg):
    log.append(f"[{time.strftime('%H:%M:%S')}] {msg}")
    del log[:-6]


def fmt(sec):
    sec = max(0, int(sec))
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def norm(s):
    """Убирает смайлики и знаки, оставляет буквы и цифры."""
    s = re.sub(r"[^\w\s]|_", " ", (s or "").lower())
    return " ".join(s.split())


def fill(text, buyer):
    return text.replace("{buyer}", buyer or "")


def private_node(my_id, other_id):
    a, b = sorted((int(my_id), int(other_id)))
    return f"users-{a}-{b}"


def parse_duration(text):
    """'90' = 90 минут; '1ч30м', '2h', '45м', '30с' тоже подходят."""
    text = text.strip().lower().replace(" ", "")
    if text.isdigit():
        return int(text) * 60 or None
    if not re.fullmatch(r"(\d+[a-zа-я]+)+", text):
        return None
    total = 0
    for num, unit in re.findall(r"(\d+)([a-zа-я]+)", text):
        n = int(num)
        if unit[0] in "чh":
            total += n * 3600
        elif unit[0] in "мm":
            total += n * 60
        elif unit[0] in "сs":
            total += n
        else:
            return None
    return total or None


def beep():
    try:
        import winsound
        for _ in range(6):
            winsound.Beep(1200, 400)
            time.sleep(0.1)
    except ImportError:
        for _ in range(6):
            sys.stdout.write("\a")
            sys.stdout.flush()
            time.sleep(0.5)


def add_timer(label, seconds, order=None):
    with lock:
        new_id = max([t["id"] for t in timers], default=0) + 1
        timers.append({"id": new_id, "label": label,
                       "end": time.time() + seconds, "done": False, "order": order})
        save_timers()
    return new_id


# ---------- таймеры аренды ----------
def ticker():
    while True:
        now = time.time()
        finished = []
        with lock:
            for t in timers:
                if not t["done"] and t["end"] <= now:
                    t["done"] = True
                    finished.append(t["label"])
            if finished:
                save_timers()
        for label in finished:
            note(f"ВРЕМЯ ВЫШЛО: {label}")
            threading.Thread(target=beep, daemon=True).start()
        time.sleep(1)


def start_rental_if_needed(order):
    desc = norm(order.description)
    for lot in config["lots"]:
        key = norm(lot["name"])
        if key and key in desc:
            oid = str(order.id)
            with lock:
                if any(t.get("order") == oid for t in timers):
                    return
            amount = getattr(order, "amount", 1) or 1
            seconds = lot["seconds"] * amount
            add_timer(f"{lot['name']} (#{oid}, {order.buyer_username})", seconds, oid)
            note(f"Заказ #{oid}: таймер {fmt(seconds)} запущен")
            return


# ---------- модули автоматики ----------
def on_new_order(acc, order):
    start_rental_if_needed(order)
    cfg = config["greeting"]
    oid = str(order.id)
    if cfg["enabled"] and cfg["text"].strip() and oid not in state["greeted"]:
        node = private_node(acc.id, order.buyer_id)
        acc.send_message(node, fill(cfg["text"], order.buyer_username),
                         chat_name=order.buyer_username)
        state["greeted"] = (state["greeted"] + [oid])[-500:]
        save_state()
        note(f"Приветствие отправлено: {order.buyer_username}")


def match_rule(text):
    t = norm(text)
    for rule in config["autoreply"]["rules"]:
        for key in rule["keys"]:
            k = norm(key)
            if k and k in t:
                return rule["text"]
    return None


def chat_cycle(acc, open_orders):
    if not config["autoreply"]["enabled"] or not config["autoreply"]["rules"]:
        return
    for o in open_orders[:8]:
        node = private_node(acc.id, o.buyer_id)
        history = acc.get_chat_history(node, interlocutor_username=o.buyer_username)
        if not history:
            continue
        newest = max(m.id for m in history)
        last = state["chat_last"].get(node)
        state["chat_last"][node] = newest
        if last is None:
            continue  # первый взгляд на чат: старые сообщения не трогаем
        for m in history:
            if m.id <= last or not m.text:
                continue
            if m.author_id == acc.id or getattr(m, "by_bot", False):
                continue
            if m.type is not None and m.type != fp_types.MessageTypes.NON_SYSTEM:
                continue
            reply = match_rule(m.text)
            if reply:
                acc.send_message(node, fill(reply, o.buyer_username),
                                 chat_name=o.buyer_username)
                note(f"Автоответ для {o.buyer_username}")
                break
    save_state()


def reviews_cycle(acc):
    cfg = config["reviews"]
    if not cfg["enabled"]:
        return
    _, orders = acc.get_sells(include_paid=False, include_refunded=False)
    now = datetime.datetime.now()
    max_age = datetime.timedelta(days=cfg["max_age_days"])
    candidates = []
    for o in orders:
        if str(o.id) in state["reviews_done"]:
            continue
        try:
            if now - o.date > max_age:
                continue
        except Exception:
            pass
        candidates.append(o)
    for o in candidates[:12]:
        order = acc.get_order(str(o.id))
        rv = order.review
        if rv is None or not rv.stars:
            time.sleep(1.5)
            continue  # отзыва ещё нет, посмотрим в следующий раз
        if not rv.reply:
            template = cfg["texts"].get(str(rv.stars)) or cfg["texts"].get("5", "")
            if template.strip():
                acc.send_review(str(o.id), fill(template, order.buyer_username), rv.stars)
                note(f"Ответ на отзыв ({rv.stars}★) от {order.buyer_username}")
        state["reviews_done"] = (state["reviews_done"] + [str(o.id)])[-1000:]
        save_state()
        time.sleep(1.5)


def raise_cycle(acc, cache):
    if not config["raise"]["enabled"]:
        return
    now = time.time()
    if now - cache.get("at", 0) > 3600:
        cats = {}
        for lot in acc.get_user(acc.id).get_lots():
            sc = lot.subcategory
            if sc.type is fp_types.SubCategoryTypes.COMMON:
                cats[sc.category.id] = sc.category.name
        cache["cats"], cache["at"] = cats, now
    for cid, name in cache.get("cats", {}).items():
        info = raise_info.setdefault(cid, {"name": name, "next": 0, "msg": "ещё не поднимали"})
        if info["next"] > now:
            continue
        try:
            acc.raise_lots(cid)
            info["next"] = now + 4 * 3600 + 30
            info["msg"] = f"поднято в {time.strftime('%H:%M')}"
            note(f"Подняты лоты: {name}")
        except RaiseError as e:
            wait = e.wait_time if e.wait_time else 600
            wait = min(max(wait, 60), 6 * 3600)
            info["next"] = now + wait + 5
            info["msg"] = f"ждём {fmt(wait)}"


def run_module(name, fn, *args):
    try:
        result = fn(*args)
        errors.pop(name, None)
        return result
    except Exception as e:
        errors[name] = f"{type(e).__name__}: {e}"[:200]
        return None


def worker():
    seen = None
    open_orders = []
    cache = {}
    last_run = {"chat": 0, "reviews": 0}
    while True:
        try:
            acc = Account(config["golden_key"], user_agent=UA).get()
            status["text"] = f"подключено как {acc.username}"
            status["last_error"] = ""
            while True:
                now = time.time()
                try:
                    _, orders = acc.get_sells(include_closed=False, include_refunded=False)
                    errors.pop("заказы", None)
                except Exception as e:
                    errors["заказы"] = f"{type(e).__name__}: {e}"[:200]
                    orders = None
                if orders is not None:
                    open_orders = orders
                    if seen is None:
                        seen = {str(o.id) for o in orders}
                    else:
                        for o in orders:
                            if str(o.id) not in seen:
                                seen.add(str(o.id))
                                run_module("новый заказ", on_new_order, acc, o)
                if now - last_run["chat"] > 20:
                    last_run["chat"] = now
                    run_module("чат", chat_cycle, acc, open_orders)
                if now - last_run["reviews"] > 300:
                    last_run["reviews"] = now
                    run_module("отзывы", reviews_cycle, acc)
                run_module("поднятие", raise_cycle, acc, cache)
                time.sleep(10)
        except Exception as e:
            status["text"] = "ОШИБКА СОЕДИНЕНИЯ (повтор через 15 сек)"
            status["last_error"] = f"{type(e).__name__}: {e}"[:300]
        time.sleep(15)


# ---------- экраны ----------
def clear():
    os.system("cls" if os.name == "nt" else "clear")


def onoff(v):
    return "ВКЛ" if v else "ВЫКЛ"


def show_lots():
    print("--- Лоты для аренды ---")
    if not config["lots"]:
        print("Пока пусто. Добавьте лот через пункт 2.")
    for i, lot in enumerate(config["lots"], 1):
        print(f"{i}. {lot['name']}  -  {fmt(lot['seconds'])}")


def add_lot():
    print("--- Добавить лот для аренды ---")
    name = input("Часть названия лота (смайлики не нужны): ").strip()
    if not norm(name):
        print("В названии должны быть буквы или цифры. Отменено.")
        return
    dur = parse_duration(input("Время аренды (например 60, 1ч30м, 2h): "))
    if not dur:
        print("Не понял время. Отменено.")
        return
    config["lots"].append({"name": name, "seconds": dur})
    save_config()
    print(f"Добавлено: {name} - {fmt(dur)}")


def delete_lot():
    show_lots()
    if not config["lots"]:
        return
    s = input("Номер лота для удаления (Enter - отмена): ").strip()
    if s.isdigit() and 1 <= int(s) <= len(config["lots"]):
        removed = config["lots"].pop(int(s) - 1)
        save_config()
        print("Удалён:", removed["name"])


def manual_timer():
    print("--- Ручной таймер ---")
    label = input("Название (например, ник покупателя): ").strip() or "Ручной таймер"
    dur = parse_duration(input("Время (например 60, 1ч30м, 2h): "))
    if not dur:
        print("Не понял время. Отменено.")
        return
    add_timer(label, dur)
    print(f"Запущен: {label} - {fmt(dur)}")


def timers_screen():
    """Живой экран. Выход - любая клавиша."""
    os.system("")
    try:
        import msvcrt
    except ImportError:
        msvcrt = None
    try:
        while True:
            now = time.time()
            lines = ["--- ТАЙМЕРЫ (любая клавиша - назад) ---", ""]
            with lock:
                for t in timers:
                    if t["done"]:
                        lines.append(f"[{t['id']}] {t['label']}: ЗАКОНЧЕН")
                    else:
                        lines.append(f"[{t['id']}] {t['label']}: {fmt(t['end'] - now)}")
                if not timers:
                    lines.append("Таймеров нет.")
            sys.stdout.write("\033[H\033[J" + "\n".join(lines) + "\n")
            sys.stdout.flush()
            for _ in range(10):
                if msvcrt and msvcrt.kbhit():
                    msvcrt.getch()
                    return
                time.sleep(0.1)
    except KeyboardInterrupt:
        return


def stop_timer():
    with lock:
        if not timers:
            print("Таймеров нет.")
            return
        for t in timers:
            state_txt = "закончен" if t["done"] else fmt(t["end"] - time.time())
            print(f"[{t['id']}] {t['label']}: {state_txt}")
    s = input("Номер таймера, чтобы убрать (Enter - отмена): ").strip()
    if s.isdigit():
        with lock:
            before = len(timers)
            timers[:] = [t for t in timers if t["id"] != int(s)]
            save_timers()
        print("Убран." if len(timers) < before else "Такого номера нет.")


def edit_greeting():
    print("Сейчас:", config["greeting"]["text"])
    print("{buyer} подставит ник покупателя.")
    new = input("Новый текст (Enter - оставить): ").strip()
    if new:
        config["greeting"]["text"] = new
        save_config()


def rules_menu():
    while True:
        clear()
        print("--- Правила автоответа в чате ---")
        rules = config["autoreply"]["rules"]
        if not rules:
            print("Правил нет.")
        for i, r in enumerate(rules, 1):
            print(f"{i}. [{', '.join(r['keys'])}] -> {r['text']}")
        print("\nа - добавить правило, номер - удалить, Enter - назад")
        c = input("> ").strip().lower()
        if c in ("a", "а"):
            keys = [k.strip() for k in input("Слова-триггеры через запятую: ").split(",") if k.strip()]
            text = input("Ответ ({buyer} - ник покупателя): ").strip()
            if keys and text:
                rules.append({"keys": keys, "text": text})
                save_config()
        elif c.isdigit() and 1 <= int(c) <= len(rules):
            rules.pop(int(c) - 1)
            save_config()
        elif c == "":
            return


def review_texts_menu():
    while True:
        clear()
        print("--- Тексты ответов на отзывы ---")
        for star in "54321":
            print(f"{star}★: {config['reviews']['texts'].get(star, '')}")
        print("\nВведите число звёзд (1-5), чтобы изменить текст. Enter - назад.")
        c = input("> ").strip()
        if c in list("12345"):
            print("{buyer} подставит ник покупателя.")
            new = input("Новый текст (Enter - оставить): ").strip()
            if new:
                config["reviews"]["texts"][c] = new
                save_config()
        elif c == "":
            return


def raise_status():
    print("--- Поднятие лотов ---")
    if not raise_info:
        print("Данных пока нет (включите поднятие и подождите минуту).")
    for cid, info in raise_info.items():
        left = info["next"] - time.time()
        extra = f", следующая попытка через {fmt(left)}" if left > 0 else ""
        print(f"{info['name']}: {info['msg']}{extra}")


def settings_menu():
    while True:
        clear()
        print("--- Автоматика ---")
        print(f"1 - Автоподнятие лотов: {onoff(config['raise']['enabled'])}")
        print(f"2 - Приветствие покупателю: {onoff(config['greeting']['enabled'])}")
        print(f"3 - Автоответы в чате: {onoff(config['autoreply']['enabled'])}")
        print(f"4 - Ответы на отзывы: {onoff(config['reviews']['enabled'])}")
        print("5 - Текст приветствия")
        print("6 - Правила автоответа в чате")
        print("7 - Тексты ответов на отзывы")
        print("8 - Состояние поднятия лотов")
        print("0 - Назад")
        c = input("> ").strip()
        if c == "1":
            config["raise"]["enabled"] = not config["raise"]["enabled"]
            save_config()
        elif c == "2":
            config["greeting"]["enabled"] = not config["greeting"]["enabled"]
            save_config()
        elif c == "3":
            config["autoreply"]["enabled"] = not config["autoreply"]["enabled"]
            save_config()
        elif c == "4":
            config["reviews"]["enabled"] = not config["reviews"]["enabled"]
            save_config()
        elif c == "5":
            edit_greeting()
        elif c == "6":
            rules_menu()
        elif c == "7":
            review_texts_menu()
        elif c == "8":
            clear()
            raise_status()
            input("\nEnter - назад")
        elif c == "0":
            return


def main():
    load_config()
    state.update(load_json(STATE_FILE, {}))
    for k, v in (("reviews_done", []), ("greeted", []), ("chat_last", {})):
        state.setdefault(k, v)
    timers.extend(load_json(TIMERS_FILE, []))

    if not config.get("golden_key"):
        print("Первый запуск. Вставьте golden_key (его никому нельзя показывать).")
        config["golden_key"] = input("golden_key: ").strip()
        save_config()

    threading.Thread(target=ticker, daemon=True).start()
    threading.Thread(target=worker, daemon=True).start()

    while True:
        with lock:
            active = sum(1 for t in timers if not t["done"])
        clear()
        print("===== FunPay бот =====")
        print("Статус:", status["text"])
        if status["last_error"]:
            print("Причина:", status["last_error"])
        print(f"Таймеров: {active} | Поднятие: {onoff(config['raise']['enabled'])} | "
              f"Чат: {onoff(config['autoreply']['enabled'])} | "
              f"Отзывы: {onoff(config['reviews']['enabled'])}")
        for name, err in list(errors.items()):
            print(f"! {name}: {err}")
        if log:
            print("\nПоследние события:")
            for line in log:
                print("  " + line)
        print()
        print("1 - Лоты для аренды")
        print("2 - Добавить лот для аренды")
        print("3 - Таймеры (живой экран)")
        print("4 - Запустить таймер вручную")
        print("5 - Удалить лот")
        print("6 - Убрать таймер")
        print("7 - Автоматика (поднятие, автоответы, отзывы)")
        print("0 - Выход")
        choice = input("> ").strip()

        if choice == "0":
            break
        if choice == "7":
            settings_menu()
            continue
        actions = {"1": show_lots, "2": add_lot, "3": timers_screen,
                   "4": manual_timer, "5": delete_lot, "6": stop_timer}
        action = actions.get(choice)
        if action:
            clear()
            action()
            if choice != "3":
                input("\nEnter - назад в меню")


if __name__ == "__main__":
    main()
