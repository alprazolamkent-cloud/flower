"""Сайт для телефона в Wi-Fi магазина: доставки дня и остатки — без интернета и мессенджеров.

Страницы рисуются на сервере простым HTML с крупными кнопками под палец. К базе обращается
только главный поток программы: сюда запросы передаёт web_server через очередь.
"""

import html
import secrets
from datetime import date, datetime, time, timedelta
from urllib.parse import quote

from . import order_ops
from .client_bot import QR_FILE, client_settings
from .db import ORDER_STATUS, Database, ShowcaseItem, User, UserError
from .delivery_dialog import money
from .labels import Label, labels_html
from .loyalty import norm_phone
from .photos import shrink
from .stock import PAYMENTS, CartLine, Recipe, StockError, qty_text
from .stock_settings import price_markup

SESSION_HOURS = 12
COOKIE = "aloflorist_session"

PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} — AloFlorist</title><style>
* {{ box-sizing: border-box; }}
body {{ margin: 0; font-family: Arial, sans-serif; background: #fdf5f8; color: #3a2a30; }}
header {{ background: #d63384; color: #fff; padding: 10px 14px; display: flex; align-items: center;
          gap: 14px; flex-wrap: wrap; position: sticky; top: 0; }}
header b {{ font-size: 18px; }}
header a {{ color: #fff; text-decoration: none; padding: 6px 10px; border-radius: 8px; }}
header a.here {{ background: rgba(255,255,255,.25); font-weight: bold; }}
header .who {{ margin-left: auto; font-size: 14px; }}
main {{ padding: 12px; max-width: 760px; margin: 0 auto; }}
.card {{ background: #fff; border: 1px solid #f1c3d3; border-radius: 12px; padding: 12px 14px;
         margin-bottom: 10px; }}
.card.done {{ opacity: .55; }}
.time {{ font-weight: bold; color: #d63384; }}
.items {{ font-size: 17px; margin: 4px 0; }}
.addr {{ color: #6b5560; font-size: 14px; white-space: pre-line; }}
.row {{ display: flex; gap: 8px; margin-top: 8px; }}
button, .btn {{ font-size: 16px; padding: 10px 14px; border-radius: 10px; border: 1px solid #d63384;
       background: #fff; color: #d63384; cursor: pointer; flex: 1; }}
button.on {{ background: #2e9e5b; border-color: #2e9e5b; color: #fff; }}
button.del {{ background: #d63384; color: #fff; }}
input {{ font-size: 16px; padding: 10px 12px; border: 1px solid #e3b7c8; border-radius: 10px;
        width: 100%; margin-bottom: 10px; }}
.login {{ max-width: 340px; margin: 15vh auto 0; text-align: center; }}
.error {{ color: #c0392b; margin-bottom: 8px; }}
table {{ width: 100%; border-collapse: collapse; background: #fff; }}
td, th {{ padding: 8px 10px; border-bottom: 1px solid #f5dde6; text-align: left; font-size: 15px; }}
th {{ color: #d63384; }}
tr.low td {{ color: #c0392b; font-weight: bold; }}
.cat {{ background: #fbe9f1; font-weight: bold; }}
.gray {{ color: #6b5560; font-size: 13px; }}
a.card {{ display: block; text-decoration: none; color: inherit; }}
select {{ font-size: 16px; padding: 10px 12px; border: 1px solid #e3b7c8; border-radius: 10px;
         width: 100%; margin-bottom: 10px; background: #fff; }}
a.btn {{ display: block; text-align: center; text-decoration: none; }}
a.btn.del, button.del {{ background: #d63384; color: #fff; }}
.here2 {{ background: #d63384; color: #fff; }}
.st-new {{ color: #e67e22; font-weight: bold; }}
.st-priced {{ color: #2980b9; font-weight: bold; }}
.st-paid_claimed {{ color: #c0392b; font-weight: bold; }}
.st-confirmed {{ color: #2e9e5b; font-weight: bold; }}
.st-rejected {{ color: #6b5560; }}
h3 {{ margin: 4px 0 10px; }}
button.mini {{ flex: none; padding: 6px 12px; font-size: 15px; }}
.card.showcase {{ display: flex; gap: 12px; align-items: center; }}
.card.showcase .grow {{ flex: 1; }}
.thumb {{ width: 72px; height: 72px; object-fit: cover; border-radius: 10px; flex: none; }}
.thumb.none {{ display: flex; align-items: center; justify-content: center; background: #fbe9f1;
               color: #b58a9c; font-size: 11px; text-align: center; }}
.badge {{ background: #d63384; color: #fff; border-radius: 10px; padding: 1px 8px; font-size: 13px; }}
.thread {{ display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }}
.msg {{ max-width: 85%; padding: 8px 12px; border-radius: 14px; background: #fff;
        border: 1px solid #f1c3d3; white-space: pre-line; }}
.msg.in {{ align-self: flex-start; }}
.msg.out {{ align-self: flex-end; background: #fbd9e8; }}
.msg .meta {{ font-size: 11px; color: #6b5560; margin-top: 3px; }}
form.reply {{ display: flex; gap: 8px; position: sticky; bottom: 8px; }}
form.reply input {{ margin-bottom: 0; }}
form.reply button {{ flex: none; }}
input[type=file] {{ padding: 8px 0; }}
form.inline {{ display: inline; }}
td.qty form {{ display: flex; align-items: center; gap: 4px; }}
details summary {{ padding: 8px 0; color: #d63384; cursor: pointer; }}
input.tiny {{ width: 64px; margin-bottom: 0; padding: 6px 8px; }}
label {{ display: block; margin-bottom: 10px; font-size: 15px; }}
</style></head><body>{body}</body></html>"""


def _esc(text: str) -> str:
    return html.escape(str(text))


def _page(title: str, body: str) -> bytes:
    return PAGE.format(title=_esc(title), body=body).encode("utf-8")


def _redirect(to: str, headers: dict | None = None) -> tuple[int, dict, bytes]:
    return 303, {"Location": to, **(headers or {})}, b""


class WebApp:
    """Маршруты сайта. Все методы вызываются в главном потоке программы."""

    def __init__(self, db: Database, on_assembled=None, on_delivered=None, on_change=None,
                 send_to_client=None, notify_admin=None, sale_shift_id=None):
        self.db = db
        self.on_assembled = on_assembled  # колбэки главного окна: сообщить клиенту, попросить фото
        self.on_delivered = on_delivered
        self.on_change = on_change  # обновить таблицу доставок в программе
        # заказы из бота: отправка клиенту, уведомление администраторам, смена для продажи
        self.send_to_client = send_to_client or (lambda *a, **k: None)
        self.notify_admin = notify_admin
        self.sale_shift_id = sale_shift_id
        self.sessions: dict[str, tuple[User, datetime]] = {}  # токен → (сотрудник, действует до)
        self.carts: dict[str, dict] = {}  # токен → корзина продажи
        self.supply_carts: dict[str, dict] = {}  # токен → приёмка поставки: поставщик и строки
        self.bouquet_builds: dict[str, list[dict]] = {}  # токен → состав собираемого букета [{id, qty}]

    # ----- сессии -----

    def _user(self, cookies: dict) -> User | None:
        token = cookies.get(COOKIE, "")
        saved = self.sessions.get(token)
        if not saved:
            return None
        user, until = saved
        if until < datetime.now():
            self.sessions.pop(token, None)
            return None
        self.sessions[token] = (user, datetime.now() + timedelta(hours=SESSION_HOURS))
        return user

    def _login(self, form: dict) -> tuple[int, dict, bytes]:
        user = self.db.authenticate(form.get("login", ""), form.get("password", ""))
        if user is None:
            return 200, {}, _page("Вход", _LOGIN_BODY.format(error='<div class="error">Неверный логин или пароль.</div>'))
        token = secrets.token_hex(16)
        self.sessions[token] = (user, datetime.now() + timedelta(hours=SESSION_HOURS))
        self.db.log_action(user, "Вход на сайт с телефона", "")
        return _redirect("/", {"Set-Cookie": f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; "
                                             f"Max-Age={SESSION_HOURS * 3600}"})

    # ----- маршруты -----

    def handle(self, method: str, path: str, form: dict, cookies: dict,
               files: dict | None = None) -> tuple[int, dict, bytes]:
        if path == "/login":
            if method == "POST":
                return self._login(form)
            return 200, {}, _page("Вход", _LOGIN_BODY.format(error=""))
        user = self._user(cookies)
        if user is None:
            return _redirect("/login")
        if path == "/logout":
            self.sessions.pop(cookies.get(COOKIE, ""), None)
            return _redirect("/login", {"Set-Cookie": f"{COOKIE}=; Path=/; Max-Age=0"})
        if path == "/toggle" and method == "POST":
            return self._toggle(user, form)
        if path == "/orders":
            return 200, {}, _page("Заказы", self._orders_page(user))
        if path == "/order":
            return 200, {}, _page("Заказ", self._order_page(user, form))
        if path == "/order/price" and method == "POST":
            return self._order_price(user, form)
        if path == "/order/confirm":
            return self._order_confirm(user, form, method)
        if path == "/order/reject" and method == "POST":
            return self._order_reject(user, form)
        if path == "/sell":
            return 200, {}, _page("Продажа", self._sell_page(user, form, cookies))
        if path == "/sell/add" and method == "POST":
            return self._sell_add(form, cookies)
        if path == "/sell/qty" and method == "POST":
            return self._sell_qty(form, cookies)
        if path == "/sell/adjust" and method == "POST":
            return self._sell_adjust(form, cookies)
        if path == "/sell/phone" and method == "POST":
            return self._sell_phone(form, cookies)
        if path == "/sell/bonus" and method == "POST":
            return self._sell_bonus(form, cookies)
        if path == "/sell/checkout" and method == "POST":
            return self._sell_checkout(user, form, cookies)
        if path == "/supply":
            return 200, {}, _page("Поставка", self._supply_page(user, form, cookies))
        if path == "/supply/add" and method == "POST":
            return self._supply_add(form, cookies)
        if path == "/supply/update" and method == "POST":
            return self._supply_update(form, cookies)
        if path == "/supply/finish" and method == "POST":
            return self._supply_finish(user, form, cookies)
        if path == "/supply/prices" and method == "POST":
            return self._supply_prices(user, form)
        if path == "/bouquets":
            return 200, {}, _page("Сборка букетов", self._bouquets_page(user, form))
        if path == "/bouquets/new":
            return 200, {}, _page("Новый букет", self._bouquet_new_page(user, form, cookies))
        if path == "/bouquets/add" and method == "POST":
            return self._bouquet_add(form, cookies)
        if path == "/bouquets/update" and method == "POST":
            return self._bouquet_update(form, cookies)
        if path == "/bouquets/create" and method == "POST":
            return self._bouquet_create(user, form, cookies)
        if path == "/bouquets/assemble" and method == "POST":
            return self._bouquet_assemble(user, form)
        if path == "/bouquets/disassemble" and method == "POST":
            return self._bouquet_disassemble(user, form)
        if path == "/label":
            return self._label_page(user, form)
        if path == "/showcase":
            return 200, {}, _page("Витрина", self._showcase_page(user, form))
        if path == "/showcase/add" and method == "POST":
            return self._showcase_add(user, form, files or {})
        if path == "/showcase/toggle" and method == "POST":
            return self._showcase_toggle(user, form)
        if path == "/photo":
            return self._photo(form)
        if path == "/chats":
            return 200, {}, _page("Переписки", self._chats_page(user))
        if path == "/chat":
            return 200, {}, _page("Переписка", self._chat_page(user, form))
        if path == "/chat/reply" and method == "POST":
            return self._chat_reply(user, form)
        if path == "/reports":
            return 200, {}, _page("Отчёты", self._reports_page(user))
        if path == "/stock":
            return 200, {}, _page("Склад", self._stock_page(user, form.get("q", "")))
        if path == "/":
            return 200, {}, _page("Доставки", self._deliveries_page(user, form.get("day", "today")))
        return 404, {}, _page("Не найдено", '<main><div class="card">Такой страницы нет. '
                                           '<a href="/">На главную</a></div></main>')

    # ----- общие куски страниц -----

    def _header(self, user: User, here: str) -> str:
        def tab(href, name, key):
            cls = ' class="here"' if key == here else ""
            return f'<a href="{href}"{cls}>{name}</a>'

        open_orders = len(self.db.client_orders(open_only=True))
        unread = self.db.client_unread()
        return (f'<header><b>🌸</b>{tab("/", "Доставки", "deliveries")}'
                f'{tab("/orders", f"Заказы ({open_orders})" if open_orders else "Заказы", "orders")}'
                f'{tab("/sell", "Продажа", "sell")}{tab("/bouquets", "Сборка", "bouquets")}'
                f'{tab("/supply", "Поставка", "supply")}'
                f'{tab("/showcase", "Витрина", "showcase")}'
                f'{tab("/chats", f"Чаты ({unread})" if unread else "Чаты", "chats")}'
                f'{tab("/stock", "Склад", "stock")}{tab("/reports", "Отчёты", "reports")}'
                f'<span class="who">{_esc(user.name or user.login)} · <a href="/logout">выйти</a></span></header>')

    def _error_body(self, user: User, text: str, back: str) -> str:
        return (f'{self._header(user, "")}<main><div class="card">{_esc(text)}</div>'
                f'<div class="row"><a class="btn" href="{back}">← Назад</a></div></main>')

    def _error_page(self, user: User, text: str, back: str) -> tuple[int, dict, bytes]:
        return 200, {}, _page("Ошибка", self._error_body(user, text, back))

    # ----- доставки -----

    def _toggle(self, user: User, form: dict) -> tuple[int, dict, bytes]:
        back = _redirect("/?day=" + ("tomorrow" if form.get("day") == "tomorrow" else "today"))
        try:
            d = self.db.get_delivery(int(form.get("id", "0")))
        except (TypeError, ValueError):
            d = None
        if d is None:
            return back
        now = datetime.now()
        what = form.get("what")
        if what == "assembled" and not d.delivered:
            new = not d.assembled
            self.db.set_assembled(d.id, new, user.id, now)
            self.db.log_action(user, "Букет собран (сайт)" if new else "Отметка «Собрано» снята (сайт)",
                               f"№{d.id} {d.items[:60]}")
            if new and self.on_assembled:
                self.on_assembled(d.id)
        elif what == "delivered":
            new = not d.delivered
            self.db.set_delivered(d.id, new, user.id, now)
            self.db.log_action(user, "Доставлено (сайт)" if new else "Отметка «Доставлено» снята (сайт)",
                               f"№{d.id} {d.items[:60]}")
            if new and self.on_delivered:
                self.on_delivered(d.id)
        if self.on_change:
            self.on_change()
        return back

    def _deliveries_page(self, user: User, which: str) -> str:
        day = date.today() + (timedelta(days=1) if which == "tomorrow" else timedelta())
        items = [d for d in self.db.for_day(day) if d.delete_requested_at is None]
        cards = []
        for d in items:
            done = " done" if d.delivered else ""
            assembled = ('<button class="on">💐 Собран ✓</button>' if d.assembled
                         else "<button>💐 Собрать</button>")
            delivered = ('<button class="on">✓ Доставлен ✓</button>' if d.delivered
                         else '<button class="del">✓ Доставлен</button>')
            assembled_form = ("" if d.delivered else f"""<form method="post" action="/toggle" class="row">
<input type="hidden" name="id" value="{d.id}"><input type="hidden" name="what" value="assembled">
<input type="hidden" name="day" value="{which}">{assembled}</form>""")
            delivered_form = f"""<form method="post" action="/toggle" class="row">
<input type="hidden" name="id" value="{d.id}"><input type="hidden" name="what" value="delivered">
<input type="hidden" name="day" value="{which}">{delivered}</form>"""
            where = "Самовывоз" if d.address == "Самовывоз" else d.address
            cards.append(f"""<div class="card{done}">
<div class="time">{_esc(d.time or "без времени")}</div>
<div class="items">{_esc(d.items)}</div>
<div class="addr">{_esc(d.recipient)}{" · " if d.recipient else ""}{_esc(where)}</div>
{assembled_form}{delivered_form}</div>""")
        if not cards:
            cards.append('<div class="card">Доставок нет 🌷</div>')
        title = "Завтра" if which == "tomorrow" else "Сегодня"
        tabs = (f'<div class="row" style="margin-bottom:10px">'
                f'<a class="btn{" here2" if which != "tomorrow" else ""}" href="/?day=today">Сегодня</a>'
                f'<a class="btn{" here2" if which == "tomorrow" else ""}" href="/?day=tomorrow">Завтра</a></div>')
        return (self._header(user, "deliveries") + f"<main>{tabs}"
                f"<div class='gray' style='margin-bottom:8px'>{title}, {day:%d.%m.%Y} — "
                f"доставок: {len(items)}</div>{''.join(cards)}</main>")

    # ----- заказы из бота -----

    def _orders_page(self, user: User) -> str:
        orders = self.db.client_orders(open_only=True)
        cards = []
        for o in orders:
            status = ORDER_STATUS.get(o.status, o.status)
            when = "сегодня" if o.day == date.today() else f"{o.day:%d.%m}"
            cards.append(f'''<a class="card order" href="/order?id={o.id}">
<div><b>№{o.id}</b> · <span class="st-{_esc(o.status)}">{_esc(status)}</span></div>
<div class="items">{_esc(o.items.splitlines()[0] if o.items else "—")}</div>
<div class="addr">{when} {o.time} · {_esc(o.client_name or o.client_phone or "клиент")}</div></a>''')
        if not cards:
            cards.append('<div class="card">Открытых заказов нет 🌷</div>')
        return (self._header(user, "orders") + f"<main>{''.join(cards)}"
                '<div class="gray">Заказы из бота для клиентов. Новый заказ ждёт суммы, '
                '«оплата на проверке» — подтверждения.</div></main>')

    def _order_page(self, user: User, form: dict) -> str:
        try:
            o = self.db.get_client_order(int(form.get("id", "0")))
        except (TypeError, ValueError):
            o = None
        if o is None:
            return self._error_body(user, "Такого заказа нет.", "/orders")
        status = ORDER_STATUS.get(o.status, o.status)
        rows = [("Статус", f'<span class="st-{_esc(o.status)}">{_esc(status)}</span>'),
                ("Когда", f"{o.day:%d.%m.%Y} {o.time}"), ("Что", _esc(o.items)),
                ("Куда", _esc(o.address)), ("Кому", _esc(o.recipient)),
                ("Телефон", _esc(o.client_phone or "—"))]
        if o.card:
            rows.append(("Открытка", _esc(o.card)))
        if o.bonus_spent:
            rows.append(("Оплачено баллами", f"−{o.bonus_spent} ₽"))
        if o.amount:
            rows.append(("К оплате", money(o.amount) + (f" (из них доставка {money(o.delivery_fee)})"
                                                         if o.delivery_fee else "")))
        if o.has_paid_photo:
            rows.append(("Оплата", "клиент прислал скриншот перевода — проверьте в банке"))
        if o.note:
            rows.append(("Причина отказа", _esc(o.note)))
        body_rows = "".join(f'<tr><td class="gray" style="padding-right:12px" valign="top">{k}</td>'
                            f"<td>{v}</td></tr>" for k, v in rows)
        actions = []
        open_ = o.status in ("new", "priced", "paid_claimed")
        if open_:
            amount = o.amount
            if not amount and o.showcase_id:  # букет с витрины — подставить его цену
                item = self.db.get_showcase_item(o.showcase_id)
                amount = item.price if item else 0
            method_row = ""
            if client_settings()["requisites"].strip() and self.db.get_file(QR_FILE):
                method_row = ('<select name="method"><option value="both">QR или перевод</option>'
                              '<option value="qr">Только QR-код</option>'
                              '<option value="transfer">Только перевод</option></select>')
            actions.append(f'''<div class="card"><b>💳 Сумма к оплате</b>
<form method="post" action="/order/price">
<input type="hidden" name="id" value="{o.id}">
<input name="amount" type="number" inputmode="numeric" min="1" value="{amount or ""}" placeholder="Сумма, ₽">
<input name="fee" type="number" inputmode="numeric" min="0" value="{o.delivery_fee or ""}"
 placeholder="Из них доставка, ₽">
{method_row}
<button class="del">Отправить сумму клиенту</button></form></div>''')
        if o.status in ("priced", "paid_claimed"):
            actions.append(f'''<div class="card"><b>✅ Оплата пришла?</b>
<div class="gray">Проверьте поступление в банке — заказ попадёт в доставки, клиенту придёт подтверждение.</div>
<div class="row"><a class="btn del" href="/order/confirm?id={o.id}">Оплата пришла — принять заказ</a></div></div>''')
        if open_:
            actions.append(f'''<div class="card"><b>🚫 Отклонить</b>
<form method="post" action="/order/reject">
<input type="hidden" name="id" value="{o.id}">
<input name="reason" placeholder="Причина — её увидит клиент (можно пусто)">
<button>Отклонить заказ</button></form></div>''')
        if o.status == "confirmed":
            actions.append('<div class="card">Заказ в доставках — отметки «собрано/доставлено» '
                           'на вкладке «Доставки».</div>')
        return (self._header(user, "orders") + f'<main><h3>Заказ №{o.id}</h3>'
                f'<div class="card"><table>{body_rows}</table></div>{"".join(actions)}'
                f'<div class="row"><a class="btn" href="/orders">← Все заказы</a></div></main>')

    def _order_price(self, user: User, form: dict) -> tuple[int, dict, bytes]:
        try:
            o, can_bonus = order_ops.send_price(
                self.db, int(form.get("id", "0") or 0), int(form.get("amount", "0") or 0),
                int(form.get("fee", "0") or 0), datetime.now(), self.send_to_client,
                method=form.get("method", "both"))
        except (UserError, ValueError) as e:
            return self._error_page(user, str(e), "/orders")
        self.db.log_action(user, "Клиенту отправлена сумма (сайт)",
                           f"заказ №{o.id}: {money(o.amount)}"
                           + (f", можно списать {can_bonus} баллов" if can_bonus else ""))
        return _redirect(f"/order?id={o.id}")

    def _order_confirm(self, user: User, form: dict, method: str) -> tuple[int, dict, bytes]:
        try:
            o = self.db.get_client_order(int(form.get("id", "0")))
        except (TypeError, ValueError):
            o = None
        if o is None:
            return self._error_page(user, "Такого заказа нет.", "/orders")
        if method != "POST":  # сначала экран подтверждения — защита от случайного касания
            body = (f'{self._header(user, "orders")}<main><div class="card"><h3>Принять заказ №{o.id}?</h3>'
                    f"<div>Деньги ({money(o.amount)}) точно пришли? Заказ попадёт в доставки на "
                    f"{o.day:%d.%m} {o.time}, клиенту придёт подтверждение.</div>"
                    f'<form method="post" action="/order/confirm"><input type="hidden" name="id" value="{o.id}">'
                    '<div class="row"><button class="del">✅ Да, оплата пришла</button></div></form>'
                    f'<div class="row"><a class="btn" href="/order?id={o.id}">Назад</a></div></div></main>')
            return 200, {}, _page("Принять заказ", body)
        try:
            d, points, rate, doubled = order_ops.confirm_paid(
                self.db, o.id, user, self.sale_shift_id() if self.sale_shift_id else None,
                datetime.now(), self.send_to_client, self.notify_admin)
        except UserError as e:
            return self._error_page(user, str(e), f"/order?id={o.id}")
        self.db.log_action(user, "Заказ из бота принят (сайт)",
                           f"№{o.id}, оплачено {money(o.amount)} → доставка №{d.id}"
                           + (f", +{points} баллов" if points else ""))
        return _redirect("/orders")

    def _order_reject(self, user: User, form: dict) -> tuple[int, dict, bytes]:
        try:
            oid = int(form.get("id", "0") or 0)
        except ValueError:
            oid = 0
        reason = form.get("reason", "").strip()
        try:
            order_ops.reject(self.db, oid, user.name or user.login, reason, datetime.now(),
                             self.send_to_client)
        except UserError as e:
            return self._error_page(user, str(e), "/orders")
        self.db.log_action(user, "Заказ из бота отклонён (сайт)", f"№{oid}" + (f": {reason}" if reason else ""))
        return _redirect("/orders")

    # ----- продажа с телефона -----

    def _cart(self, cookies: dict) -> dict:
        return self.carts.setdefault(cookies.get(COOKIE, ""),
                                     {"items": [], "adjust": 0, "note": "", "phone": "", "bonus": 0})

    def _cart_lines(self, cart: dict) -> list[CartLine]:
        lines = []
        for entry in cart["items"]:
            if entry["kind"] == "r":
                r = self.db.get_recipe(entry["id"])
                if r is not None:
                    lines.append(CartLine(r.title, entry["qty"], r.sell_price, recipe_id=r.id))
            elif entry["kind"] == "x":  # своя позиция — без склада
                lines.append(CartLine(entry["title"], entry["qty"], entry["price"]))
            else:
                p = next(iter(self.db.products(ids=[entry["id"]])), None)
                if p is not None:
                    lines.append(CartLine(p.name, entry["qty"], p.price, product_id=p.id))
        return lines

    def _eligible_total(self, cart: dict) -> int:
        """Сумма, с которой идут баллы: без уценённых букетов и своих позиций."""
        total = 0
        for entry in cart["items"]:
            if entry["kind"] == "r":
                r = self.db.get_recipe(entry["id"])
                if r is not None and not r.promo_price:
                    total += round(entry["qty"] * r.sell_price)
            elif entry["kind"] == "p":
                p = next(iter(self.db.products(ids=[entry["id"]])), None)
                if p is not None:
                    total += round(entry["qty"] * p.price)
        return total

    def _bonus_limit(self, cart: dict, gross: int) -> int:
        phone = cart["phone"]
        if not phone:
            return 0
        limit = self.db.loyalty().max_spend(phone, self._eligible_total(cart))
        return max(0, min(limit, gross - cart["adjust"]))

    def _sell_add(self, form: dict, cookies: dict) -> tuple[int, dict, bytes]:
        cart = self._cart(cookies)
        kind = form.get("kind") if form.get("kind") in ("r", "x") else "p"
        try:
            if kind == "x":
                title = form.get("title", "").strip()
                price = int(form.get("price", "0") or 0)
                if not title or price <= 0:
                    return _redirect("/sell")
                cart["items"].append({"kind": "x", "id": None, "qty": 1, "title": title, "price": price})
            else:
                ident = int(form.get("id", "0"))
                for entry in cart["items"]:
                    if entry["kind"] == kind and entry["id"] == ident:
                        entry["qty"] += 1
                        break
                else:
                    cart["items"].append({"kind": kind, "id": ident, "qty": 1})
        except ValueError:
            pass
        query = form.get("q", "").strip()
        return _redirect("/sell" + ("?q=" + quote(query) if query else ""))

    def _sell_qty(self, form: dict, cookies: dict) -> tuple[int, dict, bytes]:
        cart = self._cart(cookies)
        try:
            entry = cart["items"][int(form.get("i", "-1"))]
            if form.get("d") == "x":
                cart["items"].remove(entry)
            else:
                entry["qty"] += 1 if form.get("d") == "+" else -1
                if entry["qty"] <= 0:
                    cart["items"].remove(entry)
        except (ValueError, IndexError):
            pass
        return _redirect("/sell")

    def _sell_adjust(self, form: dict, cookies: dict) -> tuple[int, dict, bytes]:
        cart = self._cart(cookies)
        gross = sum(x.amount for x in self._cart_lines(cart))
        if form.get("reset"):
            cart["adjust"], cart["note"] = 0, ""
            return _redirect("/sell")
        try:
            value = max(0, int(form.get("value", "0") or 0))
        except ValueError:
            value = 0
        rub = round(gross * value / 100) if form.get("unit") == "%" else value
        markup = form.get("mode") == "markup"
        cart["adjust"] = -rub if markup else min(rub, gross)  # скидка — не больше суммы корзины
        cart["note"] = form.get("note", "").strip()
        return _redirect("/sell")

    def _sell_phone(self, form: dict, cookies: dict) -> tuple[int, dict, bytes]:
        cart = self._cart(cookies)
        cart["phone"] = norm_phone(form.get("phone", ""))
        cart["bonus"] = 0
        return _redirect("/sell")

    def _sell_bonus(self, form: dict, cookies: dict) -> tuple[int, dict, bytes]:
        cart = self._cart(cookies)
        gross = sum(x.amount for x in self._cart_lines(cart))
        limit = self._bonus_limit(cart, gross)
        cart["bonus"] = limit - cart["bonus"] if limit else 0  # второе нажатие — отменить
        return _redirect("/sell")

    def _sell_checkout(self, user: User, form: dict, cookies: dict) -> tuple[int, dict, bytes]:
        cart = self._cart(cookies)
        lines = self._cart_lines(cart)
        if not lines:
            return _redirect("/sell")
        short = self.db.shortages(lines)
        if short and not form.get("confirm"):  # как на кассе: сначала предупреждение
            body = (f'{self._header(user, "sell")}<main><div class="card"><b>Не хватает на складе:</b>'
                    + "".join(f"<div>• {_esc(s)}</div>" for s in short)
                    + '<div class="gray">Если товар на самом деле есть — не внесли поставку, остаток уйдёт в минус.</div>'
                    f'<form method="post" action="/sell/checkout"><input type="hidden" name="confirm" value="1">'
                    f'<input type="hidden" name="payment" value="{_esc(form.get("payment", ""))}">'
                    '<div class="row"><button class="del">Всё равно продать</button></div></form>'
                    '<div class="row"><a class="btn" href="/sell">← Вернуться в корзину</a></div></div></main>')
            return 200, {}, _page("Продажа", body)
        payment = form.get("payment", "")
        phone = cart["phone"]
        gross = sum(x.amount for x in lines)
        bonus_spent = min(cart["bonus"], self._bonus_limit(cart, gross))
        now = datetime.now()
        loyalty = self.db.loyalty()
        rate = loyalty.rate(phone, now) if phone else 0
        try:
            sale_id = self.db.add_sale(lines, payment, user.id,
                                       self.sale_shift_id() if self.sale_shift_id else None, now,
                                       discount=cart["adjust"], adjust_note=cart["note"],
                                       client_phone=phone, bonus_spent=bonus_spent, loyalty_rate=rate)
        except UserError as e:
            return self._error_page(user, str(e), "/sell")
        if bonus_spent:
            loyalty.spend(phone, bonus_spent, now=now, source=f"Продажа №{sale_id}",
                          author=user.name or user.login)
        points = loyalty.accrue(phone, max(0, self._eligible_total(cart) - bonus_spent), now=now,
                                source=f"Продажа №{sale_id}", author=user.name or user.login) if phone else 0
        if points:
            self.db.set_sale_bonus(sale_id, points, rate)
        total = gross - cart["adjust"] - bonus_spent
        adjust = ("; скидка " if cart["adjust"] > 0 else "; наценка " if cart["adjust"] < 0 else "")
        if adjust:
            adjust += f"{money(abs(cart['adjust']))} — {cart['note']}"
        self.db.log_action(user, "Продажа (сайт)", f"№{sale_id}: {money(total)}, {PAYMENTS.get(payment)} — "
                           + ", ".join(f"{x.title} × {qty_text(x.qty)}" for x in lines) + adjust
                           + (f"; бонусами {bonus_spent} ₽" if bonus_spent else "")
                           + (f"; начислено {points} баллов" if points else ""))
        self.carts.pop(cookies.get(COOKIE, ""), None)
        if self.on_change:
            self.on_change()
        return _redirect(f"/sell?ok={total}")

    def _sell_page(self, user: User, form: dict, cookies: dict) -> str:
        from .stock_window import ADJUST_REASONS  # те же причины, что на кассе
        cart = self._cart(cookies)
        parts = [self._header(user, "sell"), "<main>"]
        if form.get("ok", "").isdigit():
            parts.append(f'<div class="card">✅ Продажа на {money(int(form["ok"]))} записана.</div>')
        lines = self._cart_lines(cart)
        if lines:
            gross = sum(x.amount for x in lines)
            limit = self._bonus_limit(cart, gross)
            cart["bonus"] = min(cart["bonus"], limit)
            to_pay = gross - cart["adjust"] - cart["bonus"]
            rows = "".join(
                f'<tr><td>{_esc(x.title)}</td>'
                f'<td class="qty"><form method="post" action="/sell/qty">'
                f'<input type="hidden" name="i" value="{i}"><button class="mini" name="d" value="-">−</button>'
                f'{qty_text(x.qty)}<button class="mini" name="d" value="+">＋</button></form></td>'
                f'<td>{money(x.amount)}</td>'
                f'<td><form method="post" action="/sell/qty"><input type="hidden" name="i" value="{i}">'
                f'<input type="hidden" name="d" value="x"><button class="mini">✕</button></form></td></tr>'
                for i, x in enumerate(lines))
            summary = f"по корзине {money(gross)}"
            if cart["adjust"]:
                kind = "скидка" if cart["adjust"] > 0 else "наценка"
                summary += (f' · {kind} {money(abs(cart["adjust"]))} — {_esc(cart["note"])} '
                            '<form method="post" action="/sell/adjust" class="inline">'
                            '<input type="hidden" name="reset" value="1">'
                            '<button class="mini">✕</button></form>')
            if cart["bonus"]:
                summary += f" · баллами −{cart['bonus']}"
            reasons = (*ADJUST_REASONS["discount"], *ADJUST_REASONS["markup"])
            datalist = ('<datalist id="reasons">' + "".join(f'<option value="{_esc(r)}">'
                                                            for r in reasons) + "</datalist>")
            if cart["adjust"]:
                adjust_block = ""
            else:
                adjust_block = ('<details><summary>🧮 Скидка / наценка</summary>'
                                '<form method="post" action="/sell/adjust">'
                                '<select name="mode"><option value="discount">Скидка</option>'
                                '<option value="markup">Наценка</option></select>'
                                '<input name="value" type="number" inputmode="numeric" min="0" placeholder="Сумма">'
                                '<select name="unit"><option value="₽">₽</option><option value="%">%</option></select>'
                                f'<input name="note" list="reasons" placeholder="Причина — обязательно">{datalist}'
                                '<button>Применить</button></form></details>')
            if cart["phone"]:
                balance = self.db.loyalty().balance(cart["phone"])
                bonus_btn = (f'<form method="post" action="/sell/bonus" class="inline">'
                             f'<button class="mini">{"🎁 Отменить" if cart["bonus"] else f"🎁 Списать {limit}"}</button>'
                             "</form>" if limit else '<span class="gray"> · пока нечем платить</span>')
                phone_block = (f'<div>📱 {cart["phone"]}: <b>{balance} баллов</b>{bonus_btn} '
                               '<form method="post" action="/sell/phone" class="inline">'
                               '<button class="mini">✕</button></form></div>')
            else:
                phone_block = ('<form method="post" action="/sell/phone">'
                               '<input name="phone" inputmode="tel" placeholder="📱 Телефон клиента — бонусы '
                               '(необязательно)"></form>')
            parts.append(f'<div class="card"><b>🧾 Корзина — к оплате {money(to_pay)}</b>'
                         f"<table>{rows}</table>"
                         '<form method="post" action="/sell/add"><input type="hidden" name="kind" value="x">'
                         '<div class="row"><input name="title" placeholder="✏️ Своя позиция">'
                         '<input name="price" type="number" inputmode="numeric" min="1" placeholder="Цена">'
                         '<button class="mini">＋</button></div></form>'
                         f"{adjust_block}{phone_block}"
                         f'<div class="gray">{summary}</div>'
                         '<form method="post" action="/sell/checkout"><div class="row">'
                         '<button class="del" name="payment" value="cash">💵 Наличные</button>'
                         '<button class="del" name="payment" value="card">💳 Терминал</button>'
                         '<button class="del" name="payment" value="qr">📱 QR</button>'
                         "</div></form></div>")
        query = form.get("q", "")
        needle = query.strip().casefold()

        def add_row(kind, ident, title, price):
            return (f'<tr><td>{_esc(title)}</td><td>{price} ₽</td>'
                    f'<td><form method="post" action="/sell/add">'
                    f'<input type="hidden" name="kind" value="{kind}">'
                    f'<input type="hidden" name="id" value="{ident}">'
                    f'<input type="hidden" name="q" value="{_esc(query)}">'
                    f'<button class="mini">＋</button></form></td></tr>')

        rows = [add_row("r", r.id, "💐 " + r.title, r.sell_price) for r in self.db.recipes()
                if not needle or needle in r.title.casefold()]
        rows += [add_row("p", p.id, p.name, p.price) for p in self.db.products()
                 if not needle or needle in p.name.casefold()]
        truncated = len(rows) > 150
        parts.append(f'<div class="card"><form method="get" action="/sell">'
                     f'<input name="q" value="{_esc(query)}" placeholder="Поиск товара или букета"></form>'
                     f"<table>{''.join(rows[:150])}</table>"
                     + ('<div class="gray">Показаны первые 150 — уточните поиск.</div>' if truncated else "")
                     + "</div></main>")
        return "".join(parts)

    # ----- сборка букетов -----

    def _bouquets_page(self, user: User, form: dict) -> str:
        recipes = self.db.recipes()
        used = {pid for r in recipes for pid, _ in r.items}
        names = {p.id: p for p in self.db.products(active_only=False, ids=used)}
        cards = []
        for r in recipes:
            parts = ", ".join(f"{names[pid].name} × {qty_text(q)}" for pid, q in r.items if pid in names)
            cost = sum(q * names[pid].avg_cost for pid, q in r.items if pid in names)
            cost_line = (f'<div class="gray">Себестоимость {money(round(cost))}</div>' if user.is_admin else "")
            price = f"{money(r.price)}" + (f" → <b>🔥 {money(r.sell_price)}</b>" if r.sell_price != r.price else "")
            in_bot = "" if r.in_bot else ' <span class="gray">(не на витрине бота)</span>'
            label_link = f'<a class="btn" href="/label?kind=recipe&id={r.id}" target="_blank">🏷 Штрихкод</a>'
            if r.ready > 0:
                cards.append(f'''<div class="card"><b>💐 {_esc(r.title)}</b> — {price}{in_bot}{cost_line}
<div class="addr">{_esc(parts)}</div>
<div class="gray">Готово: <b>{qty_text(r.ready)} шт</b></div>
<div class="row">
<form method="post" action="/bouquets/assemble"><input type="hidden" name="id" value="{r.id}">
<input name="qty" type="number" inputmode="numeric" min="1" value="1" class="tiny">
<button class="mini">💐 Ещё</button></form>
<form method="post" action="/bouquets/disassemble"><input type="hidden" name="id" value="{r.id}">
<input name="qty" type="number" inputmode="numeric" min="1" max="{int(r.ready)}" value="1" class="tiny">
<button class="mini">🔧 Разобрать</button></form>
{label_link}</div></div>''')
            else:
                cards.append(f'''<div class="card"><b>💐 {_esc(r.title)}</b> — {price}{in_bot}{cost_line}
<div class="addr">{_esc(parts)}</div><div class="gray">Собранных сейчас нет.</div>
<div class="row">
<form method="post" action="/bouquets/assemble"><input type="hidden" name="id" value="{r.id}">
<input name="qty" type="number" inputmode="numeric" min="1" value="1" class="tiny">
<button class="mini">💐 Собрать</button></form>
{label_link}</div></div>''')
        if not cards:
            cards.append('<div class="card">Букетов пока нет — соберите первый.</div>')
        ok = f'<div class="card">✅ { _esc(form["ok"]) }</div>' if form.get("ok") else ""
        return (self._header(user, "bouquets") + f'<main>{ok}'
                '<div class="row"><a class="btn del" href="/bouquets/new">＋ Собрать букет</a></div>'
                f'{"".join(cards)}</main>')

    def _bouquet_add(self, form: dict, cookies: dict) -> tuple[int, dict, bytes]:
        try:
            pid = int(form.get("id", "0"))
        except ValueError:
            return _redirect("/bouquets/new")
        build = self.bouquet_builds.setdefault(cookies.get(COOKIE, ""), [])
        for entry in build:
            if entry["id"] == pid:
                entry["qty"] += 1
                break
        else:
            build.append({"id": pid, "qty": 1})
        query = form.get("q", "").strip()
        return _redirect("/bouquets/new" + ("?q=" + quote(query) if query else ""))

    def _bouquet_update(self, form: dict, cookies: dict) -> tuple[int, dict, bytes]:
        build = self.bouquet_builds.get(cookies.get(COOKIE, ""), [])
        kept = []
        for i, entry in enumerate(build):
            if form.get(f"drop_{i}"):
                continue
            try:
                entry["qty"] = float(form.get(f"qty_{i}", entry["qty"]) or 0)
            except ValueError:
                pass
            if entry["qty"] > 0:
                kept.append(entry)
        self.bouquet_builds[cookies.get(COOKIE, "")] = kept
        return _redirect("/bouquets/new")

    def _shortages_text(self, items: list[tuple[int, float]], qty: int) -> list[str]:
        names = {p.id: p for p in self.db.products(active_only=False)}
        out = []
        for pid, q in items:
            p = names.get(pid)
            if p is not None and self.db.stock_of(pid) < q * qty:
                out.append(f"{p.name}: на складе {qty_text(self.db.stock_of(pid))} {p.unit}, "
                           f"нужно {qty_text(q * qty)} {p.unit}")
        return out

    def _bouquet_create(self, user: User, form: dict, cookies: dict) -> tuple[int, dict, bytes]:
        token = cookies.get(COOKIE, "")
        self._bouquet_update(form, cookies)
        build = self.bouquet_builds.get(token, [])
        if not build:
            return _redirect("/bouquets/new")
        items = [(e["id"], e["qty"]) for e in build]
        try:
            qty = max(1, int(form.get("qty", "1") or 1))
            price = int(form.get("price", "0") or 0)
        except ValueError:
            return self._error_page(user, "Проверьте числа в форме.", "/bouquets/new")
        names = {p.id: p for p in self.db.products(active_only=False)}
        cost = sum(q * names[pid].avg_cost for pid, q in items if pid in names)
        if price <= 0:
            price = int(-(-cost * price_markup() // 10) * 10)
        title = form.get("title", "").strip()
        if not title:
            main_pid, main_qty = max(items, key=lambda x: self.db._avg_cost(x[0]) * x[1])
            title = f"{names[main_pid].name} × {qty_text(main_qty)}" if main_pid in names else "Букет"
        in_bot = bool(form.get("in_bot"))
        short = self._shortages_text(items, qty)
        if short and not form.get("confirm"):
            hidden = (f'<input type="hidden" name="price" value="{price}">'
                      f'<input type="hidden" name="title" value="{_esc(title)}">'
                      f'<input type="hidden" name="qty" value="{qty}">'
                      + ('<input type="hidden" name="in_bot" value="1">' if in_bot else ""))
            body = (f'{self._header(user, "bouquets")}<main><div class="card"><b>Не хватает на складе:</b>'
                    + "".join(f"<div>• {_esc(s)}</div>" for s in short)
                    + '<div class="gray">Если на самом деле есть — не внесли поставку, остаток уйдёт в минус.</div>'
                    f'<form method="post" action="/bouquets/create">{hidden}'
                    '<input type="hidden" name="confirm" value="1">'
                    '<div class="row"><button class="del">Собрать всё равно</button></div></form>'
                    '<div class="row"><a class="btn" href="/bouquets/new">← Вернуться</a></div></div></main>')
            return 200, {}, _page("Сборка букета", body)
        recipe = Recipe(0, title, price, items=items, in_bot=in_bot)
        try:
            recipe.id = self.db.save_recipe(recipe)
            self.db.assemble(recipe.id, qty, user.id,
                             self.sale_shift_id() if self.sale_shift_id else None, datetime.now())
        except (UserError, StockError) as e:
            return self._error_page(user, str(e), "/bouquets/new")
        self.db.ensure_code("recipe", recipe.id)
        self.db.log_action(user, "Букет собран на сайте", f"{title} × {qty} по {money(price)}")
        self.bouquet_builds.pop(token, None)
        if self.on_change:
            self.on_change()
        return _redirect(f"/bouquets?ok=Собрано: {quote(title)} × {qty}")

    def _bouquet_assemble(self, user: User, form: dict) -> tuple[int, dict, bytes]:
        try:
            rid = int(form.get("id", "0"))
            qty = max(1, int(form.get("qty", "1") or 1))
        except ValueError:
            return _redirect("/bouquets")
        r = self.db.get_recipe(rid)
        if r is None:
            return _redirect("/bouquets")
        short = self._shortages_text(r.items, qty)
        if short and not form.get("confirm"):
            body = (f'{self._header(user, "bouquets")}<main><div class="card"><b>Не хватает на складе:</b>'
                    + "".join(f"<div>• {_esc(s)}</div>" for s in short)
                    + f'<form method="post" action="/bouquets/assemble"><input type="hidden" name="id" value="{rid}">'
                    f'<input type="hidden" name="qty" value="{qty}"><input type="hidden" name="confirm" value="1">'
                    '<div class="row"><button class="del">Собрать всё равно</button></div></form>'
                    '<div class="row"><a class="btn" href="/bouquets">← Назад</a></div></div></main>')
            return 200, {}, _page("Сборка букета", body)
        try:
            self.db.assemble(rid, qty, user.id, self.sale_shift_id() if self.sale_shift_id else None,
                             datetime.now())
        except (UserError, StockError) as e:
            return self._error_page(user, str(e), "/bouquets")
        self.db.log_action(user, "Букет собран на сайте", f"{r.title} × {qty}")
        if self.on_change:
            self.on_change()
        return _redirect(f"/bouquets?ok=Собрано: {quote(r.title)} × {qty}")

    def _bouquet_disassemble(self, user: User, form: dict) -> tuple[int, dict, bytes]:
        try:
            rid = int(form.get("id", "0"))
            qty = float(form.get("qty", "1") or 1)
            r = self.db.get_recipe(rid)
            if r is None:
                return _redirect("/bouquets")
            self.db.disassemble(rid, qty, {}, "", user.id,
                                self.sale_shift_id() if self.sale_shift_id else None, datetime.now())
        except (ValueError, UserError, StockError) as e:
            return self._error_page(user, str(e), "/bouquets")
        self.db.log_action(user, "Букет разобран на сайте", f"{r.title} × {qty_text(qty)} → на склад")
        if self.on_change:
            self.on_change()
        return _redirect(f"/bouquets?ok=Разобрано: {quote(r.title)} — цветы на складе")

    def _bouquet_new_page(self, user: User, form: dict, cookies: dict) -> str:
        build = self.bouquet_builds.get(cookies.get(COOKIE, ""), [])
        parts = [self._header(user, "bouquets"), "<main>"]
        if build:
            names = {p.id: p for p in self.db.products(active_only=False, ids=[e["id"] for e in build])}
            cost = sum(e["qty"] * names[e["id"]].avg_cost for e in build if e["id"] in names)
            suggested = int(-(-cost * price_markup() // 10) * 10) if cost else 0
            rows = "".join(
                f'<tr><td>{_esc(names[e["id"]].name)}</td>'
                f'<td><input name="qty_{i}" type="number" inputmode="decimal" min="0" step="any" '
                f'value="{e["qty"]:g}"></td>'
                f'<td><button class="mini" name="drop_{i}" value="1">✕</button></td></tr>'
                for i, e in enumerate(build) if e["id"] in names)
            cost_line = (f'<div class="gray">Себестоимость: {money(round(cost))} · предложена цена по наценке '
                         "— можно изменить.</div>" if user.is_admin else "")
            parts.append(f'<div class="card"><b>🌸 Новый букет</b>'
                         '<form method="post" action="/bouquets/update">'
                         f'<table>{rows}</table><button class="mini">Обновить количество</button></form>'
                         f'{cost_line}<form method="post" action="/bouquets/create">'
                         '<input name="title" placeholder="Название (пусто — по главному цветку)">'
                         f'<input name="price" type="number" inputmode="numeric" min="0" value="{suggested}" '
                         'placeholder="Цена продажи, ₽">'
                         '<input name="qty" type="number" inputmode="numeric" min="1" value="1" '
                         'placeholder="Сколько букетов">'
                         '<label><input type="checkbox" name="in_bot" checked> На витрину в боте</label>'
                         '<button class="del">💐 Собрать (штрихкод — в списке)</button></form></div>')
        else:
            parts.append('<div class="card"><b>＋ Сборка букета</b>'
                         '<div class="gray">Добавьте цветы и упаковку кнопками «＋» ниже — появится форма '
                         'названия и цены.</div></div>')
        query = form.get("q", "")
        needle = query.strip().casefold()
        found = [p for p in self.db.products() if not needle or needle in p.name.casefold()]
        rows = "".join(
            f'<tr><td>{_esc(p.name)}<div class="gray">остаток {qty_text(p.stock)} {p.unit}</div></td>'
            f'<td><form method="post" action="/bouquets/add">'
            f'<input type="hidden" name="id" value="{p.id}">'
            f'<input type="hidden" name="q" value="{_esc(query)}">'
            f'<button class="mini">＋</button></form></td></tr>'
            for p in found[:150])
        parts.append(f'<div class="card"><form method="get" action="/bouquets/new">'
                     f'<input name="q" value="{_esc(query)}" placeholder="Поиск товара"></form>'
                     f"<table>{rows}</table></div>"
                     '<div class="row"><a class="btn" href="/bouquets">← К списку букетов</a></div></main>')
        return "".join(parts)

    def _label_page(self, user: User, form: dict) -> tuple[int, dict, bytes]:
        try:
            if form.get("kind") != "recipe":
                raise ValueError
            r = self.db.get_recipe(int(form.get("id", "0")))
            copies = max(1, min(int(form.get("copies", "1") or 1), 50))
        except ValueError:
            return 404, {"Content-Type": "text/plain; charset=utf-8"}, b"not found"
        if r is None:
            return 404, {"Content-Type": "text/plain; charset=utf-8"}, b"not found"
        code = r.barcode or self.db.ensure_code("recipe", r.id)
        page = labels_html([Label(r.title, code, r.sell_price, copies)], "thermal")
        return 200, {"Content-Type": "text/html; charset=utf-8"}, page.encode("utf-8")

    # ----- приёмка поставки -----

    def _supply_cart(self, cookies: dict) -> dict:
        return self.supply_carts.setdefault(cookies.get(COOKIE, ""), {"supplier": "", "items": []})

    def _supply_add(self, form: dict, cookies: dict) -> tuple[int, dict, bytes]:
        cart = self._supply_cart(cookies)
        try:
            pid = int(form.get("id", "0"))
        except ValueError:
            return _redirect("/supply")
        for entry in cart["items"]:
            if entry["id"] == pid:
                entry["qty"] += 1
                break
        else:
            p = next(iter(self.db.products(ids=[pid])), None)
            cost = round(p.avg_cost) if p is not None else 0  # прошлая закупка — как черновик цены
            cart["items"].append({"id": pid, "qty": 1, "cost": cost})
        query = form.get("q", "").strip()
        return _redirect("/supply" + ("?q=" + quote(query) if query else ""))

    def _supply_update(self, form: dict, cookies: dict) -> tuple[int, dict, bytes]:
        cart = self._supply_cart(cookies)
        cart["supplier"] = form.get("supplier", cart["supplier"]).strip()
        kept = []
        for i, entry in enumerate(cart["items"]):
            if form.get(f"drop_{i}"):
                continue
            try:
                entry["qty"] = float(form.get(f"qty_{i}", entry["qty"]) or 0)
                entry["cost"] = float(form.get(f"cost_{i}", entry["cost"]) or 0)
            except ValueError:
                pass
            if entry["qty"] > 0:
                kept.append(entry)
        cart["items"] = kept
        return _redirect("/supply")

    def _supply_finish(self, user: User, form: dict, cookies: dict) -> tuple[int, dict, bytes]:
        cart = self._supply_cart(cookies)
        lines = [(e["id"], e["qty"], e["cost"]) for e in cart["items"] if e["qty"] > 0]
        if not lines:
            return _redirect("/supply")
        supplier = form.get("supplier", cart["supplier"]).strip()
        try:
            supply_id = self.db.add_supply(supplier, lines, user.id, datetime.now())
        except (UserError, StockError) as e:
            return self._error_page(user, str(e), "/supply")
        total = round(sum(qty * cost for _, qty, cost in lines))
        self.db.log_action(user, "Поставка (сайт)", f"№{supply_id}: {money(total)} — "
                           + ", ".join(f"#{pid} × {qty_text(qty)}" for pid, qty, _ in lines))
        cart["items"] = []  # поставщика запоминаем — следующая поставка обычно от него же
        if self.on_change:
            self.on_change()
        from .stock_settings import price_markup
        rises = self.db.price_rises(supply_id, price_markup())
        if not rises:  # ничего не подорожало — сразу готово
            return _redirect("/supply?ok=" + str(total))
        rows = "".join(
            f'<tr><td>{_esc(r.product.name)}<div class="gray">закупка {r.old_cost:.0f} → {r.new_cost:.0f} ₽</div></td>'
            f'<td><input type="checkbox" name="apply_{r.product.id}" checked></td>'
            f'<td><input name="price_{r.product.id}" type="number" inputmode="numeric" min="0" '
            f'value="{r.suggested}"></td></tr>'
            for r in rises)
        body = (f'{self._header(user, "supply")}<main><div class="card">✅ Поставка на {money(total)} принята.'
                f'<div class="gray">Но кое-что подорожало — проверьте цены продажи:</div></div>'
                f'<div class="card"><form method="post" action="/supply/prices"><table>'
                f'<tr><th>Товар</th><th>Новая цена?</th><th>Цена, ₽</th></tr>{rows}</table>'
                '<button class="del">Применить цены</button></form></div></main>')
        return 200, {}, _page("Цены после поставки", body)

    def _supply_prices(self, user: User, form: dict) -> tuple[int, dict, bytes]:
        changed = []
        for key, value in form.items():
            if not key.startswith("apply_"):
                continue
            pid = key[6:]
            try:
                price = int(form.get(f"price_{pid}", "0") or 0)
                self.db.set_price(int(pid), price)
                changed.append(f"#{pid} → {price} ₽")
            except (ValueError, StockError):
                continue
        if changed:
            self.db.log_action(user, "Новые цены после поставки (сайт)", ", ".join(changed))
        return _redirect("/supply?ok=1")

    def _supply_page(self, user: User, form: dict, cookies: dict) -> str:
        cart = self._supply_cart(cookies)
        parts = [self._header(user, "supply"), "<main>"]
        if form.get("ok"):
            done = f" на {money(int(form['ok']))}" if form["ok"].isdigit() else ""
            parts.append(f'<div class="card">✅ Поставка{done} записана, остатки обновлены.</div>')
        if cart["items"]:
            names = {p.id: p.name for p in self.db.products(ids=[e["id"] for e in cart["items"]])}
            rows = "".join(
                f'<tr><td>{_esc(names.get(e["id"], str(e["id"])))}</td>'
                f'<td><input name="qty_{i}" type="number" inputmode="decimal" min="0" step="any" '
                f'value="{e["qty"]:g}"></td>'
                f'<td><input name="cost_{i}" type="number" inputmode="decimal" min="0" step="any" '
                f'value="{e["cost"]:g}"></td>'
                f'<td><button class="mini" name="drop_{i}" value="1">✕</button></td></tr>'
                for i, e in enumerate(cart["items"]))
            total = round(sum(e["qty"] * e["cost"] for e in cart["items"]))
            parts.append(f'<div class="card"><b>📦 Поставка — {money(total)}</b>'
                         '<form method="post" action="/supply/update">'
                         f'<input name="supplier" value="{_esc(cart["supplier"])}" placeholder="Поставщик">'
                         f'<table><tr><th>Товар</th><th>Кол-во</th><th>Закупка, ₽</th><th></th></tr>{rows}</table>'
                         '<button>Обновить</button></form>'
                         '<form method="post" action="/supply/finish">'
                         f'<input type="hidden" name="supplier" value="{_esc(cart["supplier"])}">'
                         '<button class="del">✅ Принять поставку</button></form></div>')
        else:
            parts.append('<div class="card"><b>📦 Приёмка поставки</b>'
                         '<div class="gray">Найдите товар ниже и добавьте «＋», потом впишите количество '
                         'и закупочную цену.</div></div>')
        query = form.get("q", "")
        needle = query.strip().casefold()
        found = [p for p in self.db.products() if not needle or needle in p.name.casefold()]
        rows = "".join(
            f'<tr><td>{_esc(p.name)}<div class="gray">остаток {qty_text(p.stock)} {p.unit}</div></td>'
            f'<td><form method="post" action="/supply/add">'
            f'<input type="hidden" name="id" value="{p.id}">'
            f'<input type="hidden" name="q" value="{_esc(query)}">'
            f'<button class="mini">＋</button></form></td></tr>'
            for p in found[:150])
        more = ('<div class="gray">Показаны первые 150 — уточните поиск.</div>' if len(found) > 150 else "")
        parts.append(f'<div class="card"><form method="get" action="/supply">'
                     f'<input name="q" value="{_esc(query)}" placeholder="Поиск товара"></form>'
                     f"<table>{rows}</table>{more}</div></main>")
        return "".join(parts)

    # ----- витрина -----

    def _showcase_page(self, user: User, form: dict) -> str:
        cards = []
        for item in self.db.showcase():
            photo = (f'<img class="thumb" src="/photo?kind=showcase&id={item.id}" alt="">' if item.photo
                     else '<div class="thumb none">нет фото</div>')
            state = "" if item.active else '<div class="st-rejected">скрыт — нет в наличии</div>'
            toggle = "🚫 Нет в наличии" if item.active else "✅ Вернуть на витрину"
            single = " · 1️⃣ один экземпляр" if item.single else ""
            cards.append(f'''<div class="card showcase">{photo}<div class="grow">
<div><b>{_esc(item.title)}</b> — {item.price} ₽{single}</div>{state}
<form method="post" action="/showcase/toggle"><input type="hidden" name="id" value="{item.id}">
<button class="mini">{toggle}</button></form></div></div>''')
        if not cards:
            cards.append('<div class="card">Витрина пуста — добавьте первый букет.</div>')
        add_form = '''<div class="card"><b>➕ Новый букет</b>
<form method="post" action="/showcase/add" enctype="multipart/form-data">
<input name="title" placeholder="Название — например, «Нежность»">
<input name="price" type="number" inputmode="numeric" min="0" placeholder="Цена, ₽">
<input name="description" placeholder="Описание (необязательно): состав, размер">
<input name="photo" type="file" accept="image/*">
<button class="del">Добавить на витрину</button></form>
<div class="gray">Фото сразу увидят клиенты в боте.</div></div>'''
        return (self._header(user, "showcase") + f"<main>{add_form}{''.join(cards)}</main>")

    def _showcase_add(self, user: User, form: dict, files: dict) -> tuple[int, dict, bytes]:
        title = form.get("title", "").strip()
        try:
            price = int(form.get("price", "0") or 0)
        except ValueError:
            price = 0
        photo = None
        if files.get("photo") and files["photo"][1]:
            try:
                photo = shrink(files["photo"][1])
            except Exception:  # noqa: BLE001 — не картинка: добавим без фото
                photo = None
        try:
            self.db.save_showcase_item(ShowcaseItem(0, title, form.get("description", "").strip(),
                                                    price, photo=photo))
        except UserError as e:
            return self._error_page(user, str(e), "/showcase")
        self.db.log_action(user, "Витрина: добавлен букет (сайт)", f"{title} — {price} ₽")
        return _redirect("/showcase")

    def _showcase_toggle(self, user: User, form: dict) -> tuple[int, dict, bytes]:
        try:
            item = self.db.get_showcase_item(int(form.get("id", "0")))
        except ValueError:
            item = None
        if item is not None:
            item.active = not item.active
            self.db.save_showcase_item(item)
            self.db.log_action(user, "Витрина (сайт)",
                               f"«{item.title}» — {'вернули на витрину' if item.active else 'скрыли'}")
        return _redirect("/showcase")

    def _photo(self, form: dict) -> tuple[int, dict, bytes]:
        try:
            item = self.db.get_showcase_item(int(form.get("id", "0")))
        except ValueError:
            item = None
        if item is not None and item.photo:
            return 200, {"Content-Type": "image/jpeg", "Cache-Control": "max-age=3600"}, item.photo
        return 404, {"Content-Type": "text/plain; charset=utf-8"}, "нет фото".encode("utf-8")

    # ----- переписки -----

    def _chats_page(self, user: User) -> str:
        cards = []
        for chat, unread, last in self.db.client_chats():
            name = chat.name or chat.username or chat.chat_id
            badge = f' <span class="badge">{unread}</span>' if unread else ""
            preview = _esc(last.text[:80]) if last else ""
            cards.append(f'<a class="card order" href="/chat?id={quote(chat.chat_id)}">'
                         f"<div><b>{_esc(name)}</b>{badge}</div>"
                         f'<div class="addr">{preview}</div></a>')
        if not cards:
            cards.append('<div class="card">Переписок пока нет — клиенты пишут боту.</div>')
        return self._header(user, "chats") + f"<main>{''.join(cards)}</main>"

    def _chat_page(self, user: User, form: dict) -> str:
        chat_id = form.get("id", "")
        chat = self.db.client_chat(chat_id)
        if chat is None:
            return self._error_body(user, "Такой переписки нет.", "/chats")
        self.db.mark_client_read(chat_id)
        bubbles = []
        for m in self.db.client_messages(chat_id):
            side = "in" if m.incoming else "out"
            text = _esc(m.text) + (" 📷" if m.has_photo else "")
            who = f" · {_esc(m.author)}" if m.author and not m.incoming else ""
            bubbles.append(f'<div class="msg {side}">{text}'
                           f'<div class="meta">{m.at:%d.%m %H:%M}{who}</div></div>')
        name = chat.name or chat.username or chat.chat_id
        return (self._header(user, "chats") + f"<main><h3>💬 {_esc(name)}</h3>"
                f'<div class="thread">{"".join(bubbles) or "<div class=card>Пусто.</div>"}</div>'
                f'<form method="post" action="/chat/reply" class="reply">'
                f'<input type="hidden" name="id" value="{_esc(chat_id)}">'
                f'<input name="text" placeholder="Ответ клиенту…" autocomplete="off" autofocus>'
                f'<button class="del">➤</button></form></main>')

    def _chat_reply(self, user: User, form: dict) -> tuple[int, dict, bytes]:
        chat_id = form.get("id", "")
        text = form.get("text", "").strip()
        if chat_id and text:
            self.send_to_client(chat_id, text, None, None)
            self.db.log_action(user, "Ответ клиенту (сайт)", f"{chat_id}: {text[:60]}")
            if self.on_change:
                self.on_change()
        return _redirect("/chat?id=" + quote(chat_id))

    # ----- отчёты -----

    def _reports_page(self, user: User) -> str:
        today = date.today()
        start = datetime.combine(today, time.min)
        end = start + timedelta(days=1)
        rep = self.db.sales_report(start, end)
        week = self.db.sales_report(start - timedelta(days=7), end)
        deliveries = [d for d in self.db.for_day(today) if d.delete_requested_at is None]
        delivered = sum(1 for d in deliveries if d.delivered)
        payments = " · ".join(f"{PAYMENTS.get(k, k)} {money(v)}" for k, v in rep.by_payment.items()) or "—"
        top = "".join(f"<tr><td>{_esc(t)}</td><td>{qty_text(q)}</td><td>{money(s)}</td></tr>"
                      for t, q, s in rep.top[:5]) or '<tr><td colspan="3">Продаж пока нет.</td></tr>'
        open_orders = len(self.db.client_orders(open_only=True))
        return (self._header(user, "reports") + f"<main><h3>Сегодня, {today:%d.%m.%Y}</h3>"
                f'<div class="card"><b>💰 Продажи: {money(rep.revenue)}</b> (чеков: {rep.count}, '
                f'средний {money(rep.average)})<div class="gray">{payments}</div></div>'
                f'<div class="card"><b>🚚 Доставки:</b> {delivered} из {len(deliveries)} доставлено'
                f'<div class="gray">Заказов из бота ждут: {open_orders}</div></div>'
                f'<div class="card"><b>🏆 Топ продаж дня</b><table>'
                f'<tr><th>Что</th><th>Сколько</th><th>Выручка</th></tr>{top}</table></div>'
                f'<div class="card"><b>📅 За 7 дней:</b> {money(week.revenue)} '
                f'(чеков: {week.count})</div></main>')

    # ----- склад -----


    def _stock_page(self, user: User, query: str) -> str:
        needle = query.strip().casefold()
        products = [p for p in self.db.products()
                    if not needle or needle in p.name.casefold() or needle in p.barcode]
        total = len(products)
        products = sorted(products, key=lambda x: (x.category, x.name))[:300]  # слабому телефону — порциями
        rows, category = [], None
        for p in products:
            if p.category != category:
                category = p.category
                rows.append(f'<tr class="cat"><td colspan="3">{_esc(category)}</td></tr>')
            low = ' class="low"' if p.low else ""
            rows.append(f"<tr{low}><td>{_esc(p.name)}</td>"
                        f"<td>{qty_text(p.stock)} {_esc(p.unit)}</td><td>{p.price} ₽</td></tr>")
        if not rows:
            rows.append('<tr><td colspan="3">Ничего не найдено.</td></tr>')
        more = (f'<div class="gray" style="margin-top:8px">Показаны первые 300 из {total} — '
                "уточните поиск.</div>" if total > 300 else "")
        return (self._header(user, "stock") +
                f'<main><form method="get" action="/stock"><input name="q" value="{_esc(query)}" '
                f'placeholder="Поиск: название или штрихкод" autofocus></form>'
                f"<table><tr><th>Товар</th><th>Остаток</th><th>Цена</th></tr>{''.join(rows)}</table>"
                f'{more}<div class="gray" style="margin-top:8px">Красным — заканчивается.</div></main>')


_LOGIN_BODY = """<main><form method="post" action="/login" class="card login">
<h2>🌸 AloFlorist</h2>{error}
<input name="login" placeholder="Логин" autocomplete="username" autofocus>
<input name="password" type="password" placeholder="Пароль" autocomplete="current-password">
<button class="del" type="submit">Войти</button>
<div class="gray" style="margin-top:10px">Тот же логин и пароль, что в программе.</div>
</form></main>"""
