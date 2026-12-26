"""Сценарии объединённых корзин на временной SQLite-базе. Запускается из smoke_checks.py."""
import itertools
import logging
import os
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

if not os.environ.get("DATABASE_URL", "").startswith("sqlite:///") or os.environ.get("BOT_TOKEN") != "123:test":
    raise SystemExit("run through tests/smoke_checks.py: a temporary SQLite database is required")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import telebot  # noqa: E402


def network_disabled(*_args, **_kwargs):
    raise RuntimeError("network is disabled in tests")


telebot.apihelper._make_request = network_disabled

import main as m  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

logging.disable(logging.CRITICAL)
MAIN, EXTRA = "89270000001", "89270000002"
PHONES = {1: (MAIN, "Main"), 2: (EXTRA, "Extra")}
COLLECTOR = SimpleNamespace(id=901, first_name="Collector", last_name=None, username=None)
CUTOFF = m.delivery_campaign_cutoff_at()
OLD = CUTOFF - timedelta(days=3)
post_ids = itertools.count(1)
failures = []


def check(name, actual, expected):
    if actual != expected:
        failures.append(f"{name}: got {actual!r}, expected {expected!r}")


def reset(merge=True):
    with m.engine.begin() as connection:
        for table in reversed(m.Posts.metadata.sorted_tables):
            connection.execute(table.delete())
    with Session(m.engine) as session:
        for user_id, (phone, name) in PHONES.items():
            session.add(m.Clients(user_id=user_id, name=name, phone=phone, role="client"))
        session.commit()
    if merge:
        merge_carts()


def merge_carts():
    with Session(m.engine) as session:
        ok, text = m.merge_or_unmerge_delivery_carts(session, MAIN, EXTRA)
        assert ok, text
        session.commit()


def buy(user_id, price, fulfilled_at=OLD):
    post_id = next(post_ids)
    with Session(m.engine) as session:
        session.add(m.Posts(id=post_id, chat_id=1, photo="", price=price, description="item", quantity=0,
                            is_sent=True, created_at=fulfilled_at))
        session.add(m.Reservations(user_id=user_id, quantity=1, post_id=post_id, is_fulfilled=True,
                                   old_price=price, created_at=fulfilled_at, fulfilled_at=fulfilled_at))
        session.commit()


def agree(user_id, cutoff=CUTOFF):
    phone, name = PHONES[user_id]
    with Session(m.engine) as session:
        m.upsert_for_delivery_entry(session, user_id, name, phone, "address", 0, delivery_cutoff_at=cutoff)
        session.commit()


def visible():
    with Session(m.engine) as session:
        return [entry.name for entry in m.list_visible_delivery_collection_entries(session)]


def entry_id(phone):
    with Session(m.engine) as session:
        entry = m.find_for_delivery_entry_by_phone(session, phone)
        return entry.id if entry else None


def open_cart(phone):
    call = SimpleNamespace(id="1", from_user=COLLECTOR,
                           message=SimpleNamespace(chat=SimpleNamespace(id=901), message_id=1))
    m.open_delivery_collection_client(call, entry_id(phone), 0)
    with Session(m.engine) as session:
        entry = m.find_for_delivery_entry_by_phone(session, phone)
        entry = m.resolve_delivery_collection_root_entry(session, entry)
        items = m.get_or_create_delivery_collection_items(session, entry)
        return entry.name, sorted((item.user_name, item.amount) for item in items)


def place_all(delivery_id):
    with Session(m.engine) as session:
        for item in session.query(m.DeliveryCollectionItem).filter_by(delivery_id=delivery_id):
            item.placed_at = m.now_local()
        session.commit()


# Открытие корзины проверяем настоящим обработчиком, но без Telegram, печати и Google Sheets.
for name in ("safe_answer_callback_query", "safe_send_message", "show_delivery_collection_list",
             "queue_delivery_client_name_color", "queue_delivery_label_counter", "enqueue_label_print_job",
             "send_delivery_collection_item_message", "start_delivery_collection_report_to_group"):
    setattr(m, name, lambda *_args, **_kwargs: (None, False) if name.endswith("item_message") else None)
m.send_delivery_collection_item_message = lambda *_args, **_kwargs: (None, False)
m.add_delivery_collector_name_to_sheet = lambda *_args, **_kwargs: (True, None)

BOTH = ("Main", [("Extra", 900), ("Main", 1000)])

BOTH_BY_EXTRA = ("Extra", BOTH[1])


def item_order():
    with Session(m.engine) as session:
        entry = m.list_visible_delivery_collection_entries(session)[0]
        return [item.user_name for item in m.get_or_create_delivery_collection_items(session, entry)]


def list_total():
    with Session(m.engine) as session:
        return [m.calculate_delivery_entry_list_total(session, entry)
                for entry in m.list_visible_delivery_collection_entries(session)]


def sheet_phones():
    with Session(m.engine) as session:
        return {m.get_delivery_sheet_phone(session, item=item) for item in session.query(m.DeliveryCollectionItem)}


# Главный тот, кто согласился; если согласились оба — основной, в любом порядке.
for who, lead, phone, order in (
    ((1,), BOTH, MAIN, ["Main", "Extra"]),
    ((2,), BOTH_BY_EXTRA, EXTRA, ["Extra", "Main"]),
    ((1, 2), BOTH, MAIN, ["Main", "Extra"]),
    ((2, 1), BOTH, MAIN, ["Main", "Extra"]),
):
    reset(); buy(1, 1000); buy(2, 900)
    for user_id in who:
        agree(user_id)
    check(f"client {who} agreed: list", (visible(), list_total()), ([lead[0]], [1900]))
    check(f"client {who} agreed: cart", open_cart(phone), lead)
    check(f"client {who} agreed: order", item_order(), order)
    check(f"client {who} agreed: sheet row", sheet_phones(), {phone})
    delivery_id = entry_id(phone)
    place_all(delivery_id)
    check(f"client {who} agreed: finish", m.finish_delivery_collection(delivery_id, 901)[2:4], (2, 0))
    check(f"client {who} agreed: list after finish", visible(), [])
    check(f"client {who} agreed: sheet row after finish", sheet_phones(), {phone})

# Основной ещё не соглашался: на «Да» бот не должен ответить «вы уже согласились».
reset(); buy(1, 1000); buy(2, 900); agree(2)
with Session(m.engine) as session:
    check("main has not agreed yet", m.has_current_delivery_entry_for_user(session, 1, CUTOFF), False)
    check("extra has agreed", m.has_current_delivery_entry_for_user(session, 2, CUTOFF), True)

# Сборку дополнительной уже открыли: согласие основного порядок не меняет, даже после отмены.
open_cart(EXTRA); agree(1)
check("collected extra keeps leading", (visible(), open_cart(EXTRA)), (["Extra"], BOTH_BY_EXTRA))
with Session(m.engine) as session:
    m.release_delivery_collection_entry(session, m.find_for_delivery_entry_by_phone(session, EXTRA), COLLECTOR)
    session.commit()
agree(1)
check("cancelled extra keeps leading", (visible(), open_cart(EXTRA)), (["Extra"], BOTH_BY_EXTRA))

# Разъединили до сборки: в списке остаётся только согласившийся клиент.
reset(); buy(1, 1000); buy(2, 1600); agree(2); merge_carts()
check("unmerged leading extra", (visible(), list_total()), (["Extra"], [1600]))

# Три корзины: согласилась вторая дополнительная — основная в самом конце.
PHONES[3] = ("89270000003", "Third")
reset(); buy(1, 1000); buy(2, 900); buy(3, 800)
with Session(m.engine) as session:
    check("third merged", m.merge_or_unmerge_delivery_carts(session, MAIN, PHONES[3][0])[0], True)
    session.commit()
agree(3)
check("three carts: list", (visible(), list_total()), (["Third"], [2700]))
agree(2)
check("three carts: second extra agreed", (visible(), item_order()), (["Third"], ["Third", "Extra", "Main"]))
reset(); buy(1, 1000); buy(2, 900); buy(3, 800)
with Session(m.engine) as session:
    m.merge_or_unmerge_delivery_carts(session, MAIN, PHONES[3][0])
    session.commit()
agree(3); agree(2)
with Session(m.engine) as session:
    m.merge_or_unmerge_delivery_carts(session, MAIN, PHONES[3][0])
    session.commit()
check("three carts: agreed extra survives unmerge", visible(), ["Extra", "Third"])
reset(); buy(1, 1000); buy(2, 900); buy(3, 800)
with Session(m.engine) as session:
    m.merge_or_unmerge_delivery_carts(session, MAIN, PHONES[3][0])
    session.commit()
agree(3); agree(1)
check("three carts: main agreed", (visible(), item_order()), (["Main"], ["Main", "Extra", "Third"]))
del PHONES[3]

reset(merge=False); buy(1, 1000); buy(2, 900); agree(2); merge_carts()
check("merged after extra agreed", (visible(), open_cart(EXTRA)), (["Extra"], BOTH_BY_EXTRA))

# Дополнительная уже висит одна в списке (как до исправления): открытие подтягивает основную.
reset(merge=False); buy(1, 1000); buy(2, 900); agree(2)
with Session(m.engine) as session:
    session.add(m.DeliveryCartMerge(main_phone=MAIN, extra_phone=EXTRA, merge_order=1))
    session.commit()
check("old lonely extra", open_cart(EXTRA), BOTH_BY_EXTRA)

reset(); buy(2, 900); agree(2)
check("main cart is empty", (visible(), open_cart(EXTRA)), (["Extra"], ("Extra", [("Extra", 900)])))

for stale, fresh in ((2, 1), (1, 2)):
    reset(merge=False); buy(stale, 300, CUTOFF - timedelta(days=10)); agree(stale, CUTOFF - timedelta(days=7))
    merge_carts(); buy(1, 1000); buy(2, 900); agree(fresh)
    name, items = open_cart(MAIN)
    check(f"stale cutoff of client {stale}", (name, sum(amount for _user, amount in items)), ("Main", 2200))

# Дополнительную собирают отдельно, в это время соглашается основной клиент.
reset(); buy(2, 1600); agree(2); open_cart(EXTRA); buy(1, 1700); agree(1)
extra_id = entry_id(EXTRA)
check("both visible while extra is collected", sorted(visible()), ["Extra", "Main"])
check("extra stays itself", open_cart(EXTRA), ("Extra", [("Extra", 1600)]))
check("main stays itself", open_cart(MAIN), ("Main", [("Main", 1700)]))
place_all(extra_id)
check("finish extra only", m.finish_delivery_collection(extra_id, 901)[:4:2], (True, 1))
check("main is left", visible(), ["Main"])

# Основную уже собирают — дополнительная ждёт и потом собирается отдельно.
reset(); buy(1, 1600); agree(1); open_cart(MAIN); buy(2, 1700); agree(2)
main_id = entry_id(MAIN)
check("extra waits", visible(), ["Main"])
place_all(main_id)
check("finish main only", m.finish_delivery_collection(main_id, 901)[:4:2], (True, 1))
check("extra is collected next", visible(), ["Extra"])

# Порог 1500 ₽ общий.
reset(); buy(1, 1000); buy(2, 900); agree(1)
check("broadcast", sorted(user["phone"] for user in m.calculate_for_delivery(CUTOFF)), [MAIN, EXTRA])
with Session(m.engine) as session:
    check("threshold on yes", m.get_delivery_collectable_sum_for_user(session, 2, CUTOFF), 1900)
    m.cleanup_or_refresh_for_delivery_by_phone(session, MAIN)
    m.cleanup_or_refresh_for_delivery_by_phone(session, EXTRA)
    session.commit()
check("cleanup keeps merged carts", (visible(), open_cart(MAIN)), (["Main"], BOTH))

reset(merge=False); buy(1, 1000); buy(2, 900)
check("not merged: no broadcast", m.calculate_for_delivery(CUTOFF), [])

# Кнопка «Засунуть в доставку» с номером дополнительного клиента.
sent_texts = []
m.safe_send_message = lambda _bot, _chat_id, text, **_kwargs: sent_texts.append(text)
m.has_role = lambda *_args, **_kwargs: True


def push(phone):
    sent_texts.clear()
    m.process_numbers(SimpleNamespace(text=phone, from_user=COLLECTOR, chat=SimpleNamespace(id=901)))
    return sent_texts[-1]


reset(); buy(1, 1000); buy(2, 900)
check("push extra: reply", "в общей корзине" in push(EXTRA), False)
check("push extra: cart", visible(), ["Extra"])
check("push main: plain reply", "в общей корзине" in push(MAIN), False)
check("push main: cart", visible(), ["Main"])
check("push extra again: reply", f"{EXTRA} — в общей корзине: Main, {MAIN}" in push(EXTRA), True)
check("push both: cart", open_cart(MAIN), BOTH)

reset(); buy(1, 1000); agree(1); open_cart(MAIN); buy(2, 900)
check("push extra while main is collected", "появится в списке после её сборки" in push(EXTRA), True)
check("collected cart is not changed", open_cart(MAIN), ("Main", [("Main", 1000)]))

# Сборку основной отменили: при новом открытии добавленная корзина входит в неё.
with Session(m.engine) as session:
    m.release_delivery_collection_entry(session, m.find_for_delivery_entry_by_phone(session, MAIN), COLLECTOR)
    session.commit()
check("push extra after cancel", f"{EXTRA} — в общей корзине: Main, {MAIN}" in push(EXTRA), True)
check("extra joins after cancel", open_cart(MAIN), BOTH)

if failures:
    raise SystemExit("\n".join(failures))
print("delivery merge scenarios ok")
