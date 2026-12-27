"""Optional public price list, with owner approval for every increase."""

import asyncio
import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import time
from datetime import datetime
from decimal import Decimal
from urllib.parse import urlsplit

from order_config import cents, products, yuan

PERIOD = 12 * 60 * 60
MAX_BYTES = 64 * 1024
LOCK = asyncio.Lock()
LOG = logging.getLogger(__name__)
CONTROL = re.compile(r"^\s*/?(?:查进价|查进货价|查价|待调价|确认调价|忽略调价|调价记录|调价帮助)")
HELP = (
    "发「查进价」或「查进价 商品编号」获取最新报价，发「待调价」查看建议。\n"
    "单独发「确认调价 P001」或「忽略调价 P001」，请替换为实际编号。\n"
    "发「调价记录」查看已确认的变更。"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS price_schedule (
    admin TEXT PRIMARY KEY, due INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS price_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin TEXT NOT NULL, sku TEXT NOT NULL, title TEXT NOT NULL,
    base_cost INTEGER NOT NULL, base_sale INTEGER NOT NULL,
    old_cost INTEGER NOT NULL, old_sale INTEGER NOT NULL,
    cost INTEGER NOT NULL, target INTEGER NOT NULL,
    created INTEGER NOT NULL, resolved INTEGER,
    state TEXT NOT NULL, notified INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS price_pending
    ON price_reviews(admin, sku) WHERE state='pending';
CREATE INDEX IF NOT EXISTS price_by_sku ON price_reviews(admin, sku, state, id);
"""


def _endpoint(url):
    if (
        not isinstance(url, str)
        or not url.isascii()
        or len(url) > 2048
        or re.search(r"[\x00-\x20\x7f\\?#]", url)
    ):
        raise ValueError("invalid price URL")
    u = urlsplit(url)
    if (
        u.scheme != "https"
        or not u.hostname
        or u.username is not None
        or u.port not in (None, 443)
        or "%" in u.hostname
    ):
        raise ValueError("expected public HTTPS endpoint")
    # Pin the vetted address to the TCP connection. TLS and Host use the
    # original hostname. Never resolve it a second time or follow redirects.
    addrs = socket.getaddrinfo(u.hostname, 443, type=socket.SOCK_STREAM)
    if not addrs:
        raise ValueError("no address")
    for *_, address in addrs:
        ip = ipaddress.ip_address(address[0])
        if (
            not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_unspecified
            or getattr(ip, "ipv4_mapped", None)
            or getattr(ip, "sixtofour", None)
            or getattr(ip, "teredo", None)
        ):
            raise ValueError("non-public address")
    return u.hostname, addrs[0][-1][0], u.path or "/"


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, address):
        super().__init__(host, timeout=6, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        raw = socket.create_connection((self.address, 443), timeout=self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            raw.close()
            raise


def _no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate price key")
        result[key] = value
    return result


def _fetch(url):
    host, ip, path = _endpoint(url)
    conn = _PinnedHTTPS(host, ip)
    try:
        conn.request(
            "GET",
            path,
            headers={
                "Accept": "application/json",
                "Cache-Control": "no-cache",
                "Connection": "close",
            },
        )
        response = conn.getresponse()
        if response.status != 200 or response.headers.get_content_type() != "application/json":
            raise ValueError("price list unavailable")
        raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("price list too large")
    finally:
        conn.close()
    data = json.loads(raw.decode("utf-8-sig"), parse_float=Decimal, object_pairs_hook=_no_duplicates)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


async def _quotes(url, items):
    if not url or not any(p.cost > 0 for p in items):
        return {}
    try:
        data = await asyncio.wait_for(asyncio.to_thread(_fetch, url), timeout=10)
    except Exception as exc:
        # Do not put URLs, response bodies or configuration in logs.
        LOG.warning("Price lookup unavailable (%s)", type(exc).__name__)
        return {}
    result = {}
    for p in items:
        value = data.get(p.key)
        if p.cost <= 0 or type(value) not in (str, int, Decimal):
            continue
        if not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,2})?", str(value)):
            continue
        try:
            amount = cents(str(value))
        except (ValueError, ArithmeticError):
            continue
        if amount > 0:
            result[p.key] = amount
    return result


def _current(db, admin, p):
    if db is not None and p.cost > 0:
        last = db.execute(
            """SELECT base_cost, base_sale, cost, target FROM price_reviews
               WHERE admin=? AND sku=? AND state='approved' ORDER BY id DESC LIMIT 1""",
            (admin, p.key),
        ).fetchone()
        if last and (last["base_cost"], last["base_sale"]) == (p.cost, p.sale):
            return last["cost"], last["target"]
    return p.cost, p.sale


def sale(db, cfg, p):
    """Effective unit price in fen. Already-created orders retain their own price."""
    return _current(db, str(cfg.get("admin_qq", "")), p)[1]


def _pending(db, admin):
    return db.execute(
        "SELECT * FROM price_reviews WHERE admin=? AND state='pending' ORDER BY id",
        (admin,),
    ).fetchall()


def _review(db, admin, items, quotes, approve_id=None):
    """Reconcile a fresh fetch and optionally approve one unchanged proposal atomically."""
    now = int(time.time())
    approved = None
    with db:
        db.execute("BEGIN IMMEDIATE")
        for p in items:
            if p.key not in quotes or p.cost <= 0:
                continue
            cost = quotes[p.key]
            old_cost, old_sale = _current(db, admin, p)
            target = p.sale + cost - p.cost
            increase = cost > old_cost and old_sale < target <= 99_999_999
            last = db.execute(
                """SELECT * FROM price_reviews WHERE admin=? AND sku=?
                   AND state IN ('pending','ignored') ORDER BY id DESC LIMIT 1""",
                (admin, p.key),
            ).fetchone()
            if last:
                same = (
                    last["base_cost"] == p.cost
                    and last["base_sale"] == p.sale
                    and last["old_cost"] == old_cost
                    and last["old_sale"] == old_sale
                    and last["cost"] == cost
                    and last["target"] == target
                    and last["title"] == p.title
                )
                if increase and same:
                    if last["state"] == "pending" and last["id"] == approve_id:
                        db.execute(
                            "UPDATE price_reviews SET state='approved', resolved=? WHERE id=?",
                            (now, approve_id),
                        )
                        approved = last
                    continue
                db.execute(
                    "UPDATE price_reviews SET state='expired', resolved=? WHERE id=?", (now, last["id"])
                )
            if increase:
                db.execute(
                    """INSERT INTO price_reviews
                       (admin,sku,title,base_cost,base_sale,old_cost,old_sale,cost,target,created,state)
                       VALUES (?,?,?,?,?,?,?,?,?,?,'pending')""",
                    (admin, p.key, p.title, p.cost, p.sale, old_cost, old_sale, cost, target, now),
                )
    return approved


def _mark(db, rows):
    with db:
        db.executemany(
            "UPDATE price_reviews SET notified=1 WHERE id=? AND state='pending'",
            [(r["id"],) for r in rows],
        )


def _suggestions(rows):
    if not rows:
        return "暂无待确认的调价。"
    lines = ["【涨价建议，尚未生效】"]
    for r in rows:
        lines.append(
            f"P{r['id']:03d}  {r['title']}（{r['sku']}）\n"
            f"进价 {yuan(r['old_cost'])} → {yuan(r['cost'])} 元，"
            f"售价 {yuan(r['old_sale'])} → {yuan(r['target'])} 元"
        )
    code = f"P{rows[0]['id']:03d}"
    lines.append(
        f"请逐项发送「确认调价 {code}」或「忽略调价 {code}」。" "确认时重新查价，已建订单金额不变。"
    )
    return "\n".join(lines)


async def manage(d, text, quote_id):
    if str(d.uid) != str(d.admin):
        return await d.reply("该指令仅限管理员私聊。")
    if quote_id is not None:
        return await d.reply("请取消引用后单独发送查价或调价指令。")
    key = text.strip().lstrip("/")
    db, admin = d.db, str(d.admin)
    if key == "待调价":
        return await d.reply(_suggestions(_pending(db, admin)))
    if key == "调价记录":
        rows = db.execute(
            """SELECT * FROM price_reviews WHERE admin=? AND state='approved'
               ORDER BY id DESC LIMIT 10""",
            (admin,),
        )
        lines = [
            f"{datetime.fromtimestamp(r['resolved']):%Y-%m-%d %H:%M} "
            f"P{r['id']:03d} {r['title']} {yuan(r['old_sale'])} → {yuan(r['target'])} 元"
            for r in rows
        ]
        return await d.reply("\n".join(lines) or "暂无已确认的调价。")
    change = re.fullmatch(r"(确认调价|忽略调价)\s*[pP](\d{1,15})", key)
    lookup = re.fullmatch(r"(?:查进货价|查进价|查价)(?:\s+(\S+))?", key)
    if not (change or lookup):
        return await d.reply(HELP)
    async with LOCK:
        pid = int(change[2]) if change else None
        if change and change[1] == "忽略调价":
            with db:
                ignored = db.execute(
                    """UPDATE price_reviews SET state='ignored', resolved=?
                       WHERE id=? AND admin=? AND state='pending'""",
                    (int(time.time()), pid, admin),
                ).rowcount
            return await d.reply("已忽略，售价未变。" if ignored else "找不到对应的待确认建议。")
        if change and not any(r["id"] == pid for r in _pending(db, admin)):
            return await d.reply("该建议已处理或不存在，未改价。")
        items = [
            p
            for p in products(d.cfg)
            if p.cost > 0 and (not lookup or not lookup[1] or p.key == lookup[1])
        ]
        if not items or not d.cfg.get("price_url"):
            return await d.reply("请检查价格表地址、商品编号及进价基准，未改价。")
        quotes = await _quotes(d.cfg["price_url"], items)
        if not quotes:
            return await d.reply("未核实最新报价，未改价。请稍后重试。")
        approved = _review(db, admin, items, quotes, pid)
        if change:
            if not approved:
                return await d.reply("报价未核实或建议已变化，未改价。请发「查进价」查看。")
            return await d.reply(
                f"P{pid:03d} 已生效。{approved['title']} 新售价 "
                f"{yuan(approved['target'])} 元，已建订单金额不变。"
            )
        lines = []
        for p in items:
            quote = f"{yuan(quotes[p.key])} 元" if p.key in quotes else "未核实"
            lines.append(f"{p.title}（{p.key}）进价 {quote}，售价 {yuan(sale(db, d.cfg, p))} 元")
        rows = [r for r in _pending(db, admin) if r["sku"] in quotes]
        if rows:
            lines.append(_suggestions(rows))
        await d.reply("\n".join(lines))
        _mark(db, rows)


def _reserve(db, admin, now):
    # Manual checks never modify the automatic schedule.
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT due FROM price_schedule WHERE admin=?", (admin,)).fetchone()
        if row and now < row[0] <= now + PERIOD:
            return row[0] - now
        db.execute("INSERT OR REPLACE INTO price_schedule VALUES (?,?)", (admin, now + PERIOD))
    return 0


async def _poll(plugin, cfg, admin):
    from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
    from order_desk import connection

    async with LOCK:
        items = products(cfg)
        quotes = await _quotes(cfg["price_url"], items)
        if not quotes or plugin.get_config() != cfg:
            return
        with connection(cfg) as db:
            _review(db, admin, items, quotes)
            rows = [r for r in _pending(db, admin) if not r["notified"] and r["sku"] in quotes]
            if not rows:
                return
            info = await plugin.get_bot_info(cfg["bot_uuid"])
            actual = str((info.get("adapter_runtime_values") or {}).get("bot_account_id") or "")
            if (
                info.get("adapter") != "onebot-v11"
                or actual != str(cfg["bot_qq"])
                or plugin.get_config() != cfg
            ):
                return
            result = await plugin.send_message(
                bot_uuid=cfg["bot_uuid"],
                target_type="person",
                target_id=admin,
                message_chain=MessageChain([Plain(text=_suggestions(rows))]),
                timeout=20,
            )
            mid = (
                result.get("message_id")
                if isinstance(result, dict)
                else getattr(result, "message_id", None)
            )
            if mid not in (None, "", -1, "-1"):
                _mark(db, rows)


async def monitor(plugin):
    from order_desk import connection

    await asyncio.sleep(10)
    while True:
        delay = 60
        try:
            cfg = plugin.get_config()
            admin, bot = str(cfg.get("admin_qq", "")), str(cfg.get("bot_qq", ""))
            if (
                cfg.get("monitor_prices") is True
                and cfg.get("live_enabled") is True
                and cfg.get("price_url")
                and cfg.get("bot_uuid")
                and admin != bot
                and all(re.fullmatch(r"[1-9][0-9]{4,10}", s) for s in (admin, bot))
            ):
                with connection(cfg) as db:
                    delay = _reserve(db, admin, int(time.time()))
                if not delay:
                    delay = PERIOD
                    await _poll(plugin, cfg, admin)
        except Exception as exc:
            LOG.warning("Price monitor skipped (%s)", type(exc).__name__)
        await asyncio.sleep(delay)
