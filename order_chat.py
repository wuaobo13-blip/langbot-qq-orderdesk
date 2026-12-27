"""Local, non-binding recognition of one buyer message against a configured menu."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class Turn:
    kind: str
    item: str = ""
    method: str = ""
    choices: tuple[str, ...] = ()


MENU = {
    "菜单",
    "价格表",
    "价目表",
    "商品列表",
    "商品",
    "套餐",
    "下单",
    "购买",
    "我要下单",
    "订阅",
    "订单帮助",
    "查看价格表",
}
MENU_QUERY = re.compile(
    r"(?:请问|想看看|看看|你家|你们|现在|还有|都|有|一下|能看下)*(?:哪些|什么|啥|所有|全部)?(?:商品列表|商品|套餐|价格表|价目表)(?:呢|吗|呀|啊)?\??"
)
# These two commands require the whole message, before stripping any formatting
# or seller-defined aliases. A payment report is never proof of receipt.
CONFIRM = re.compile(
    r"(?:嗯|好|好的|那就|可以了|麻烦|请|帮我|给我|我)?"
    r"(?:确认(?:订单|下单|购买|支付|付款)?|确定(?:订单|下单|购买)|"
    r"发(?:给我|个|一下)?(?:收款|付款|支付|二维)?码|下单吧|就买这个了|就这么定了)"
    r"(?:吧|啦|谢谢|了)?"
)
PAID = re.compile(
    r"(?:我|我这边|这边)?(?:已经|刚刚|刚才|刚|已)?"
    r"(?:已付(?:款)?|已支付|已转账|付了|付过了|付好了|付款了|付完了|"
    r"付完款了|付款成功|支付成功|支付了|转了|转账了|转完了|打款了|付好款了)"
    r"(?:了|哈|请查收|查收一下)?"
)
ORDER_NUMBER = re.compile(r"(?:订单(?:编号|号)?|单号|交易号|编号|账号)(?:为|是)?[#-]?\d|第.+订单")
QUESTION = re.compile(
    r"[?？]|请问|能否|可不可以|能不能|是否|怎么|如何|支持|如果|假如|万一|要是|假设|比如|[呢吗嘛么]$"
)
PAUSE = re.compile(
    r"先不|别|不要|不想|不用|不打算|不买|不选|不付|不确认|不急|不是|没(?:有|想好|确认|付)|暂缓|等等|再看看|考虑|稍等|等一下|等会|晚点|明天|取消"
)
PRICE = re.compile(
    r"价格|询价|问价|报价|报个价|多少钱|多钱|怎么卖|啥价|什么价|价钱|售价|多少元|怎么收费|费用|价位"
)
WARRANTY = re.compile(r"质保|售后|保修|保多久|保几天|多久保|掉订|掉会员|退费|退款|换货|赔付")
TERMS = re.compile(r"须知|注意事项|购买条件|限制|要求|有效期|到期|续费|叠加|覆盖|使用说明|怎么用")
HELP = re.compile(r"付款|购买|下单|怎么买|怎么付|支付|转账|收款|付钱|打款|结账|二维码|发码|扫码")
ORDINAL = re.compile(
    r"(?:那就|那我|我想|我|就)?(?:选择|选|换成|改成|换|下单|购买|买|要)?"
    r"第?([1-9][0-9]?|[一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九])"
    r"(?:个|款|号|档)?(?:商品|套餐)?(?:吧|就行)?"
)
# Consume only ordinary purchase words around the matched spans. Unrecognised
# qualifiers can describe an entirely different item or a disputed payment.
FILLER = re.compile(
    r"麻烦|谢谢|帮忙|给我|帮我|下单|购买|订阅|开通|选购|选择|换成|改成|"
    r"改用|换用|付款|支付|结账|扫码|商品|套餐|一个|一份|一件|就行|可以了|"
    r"[请我想要买订开来个选用付走改换就那这个的好行了吧呀啊嗯啦]"
)


def _norm(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _compact(text):
    return re.sub(r"[\s,，、。!！:：~～]+", "", text)


def _ordinal(number):
    if number.isdecimal():
        return int(number)
    digits = "零一二三四五六七八九"
    left, sep, right = number.partition("十")
    if not sep:
        return digits.index(left)
    return (digits.index(left) if left else 1) * 10 + (digits.index(right) if right else 0)


def _tokens(text, products, methods):
    """Longest literal first. Preserve tied aliases and never evaluate config as regex."""
    names = {}
    for product in products:
        for word in (product.title, *product.aliases):
            names.setdefault(_norm(word).strip(), set()).add(("product", product.key))
    for name, aliases in methods.items():
        for word in (name, *aliases):
            names.setdefault(_norm(word).strip(), set()).add(("method", name))
    spans = []
    for word, targets in names.items():
        if not word or word.isdecimal():
            continue
        # Extra whitespace is harmless inside multi-word labels. Keep ASCII
        # boundaries so an alias such as "ab" cannot match "abc" or "ab2".
        pattern = r"\s*".join(map(re.escape, word.split()))
        if re.match("[a-z0-9_]", word):
            pattern = r"(?<![a-z0-9_])" + pattern
        if re.search("[a-z0-9_]$", word):
            pattern += r"(?![a-z0-9_])"
        for m in re.finditer(pattern, text):
            spans.append((m.start(), m.end(), targets))
    selected = []
    for start, end, targets in sorted(spans, key=lambda x: x[0] - x[1]):
        if not any(start < b and end > a for a, b, _ in selected):
            selected.append((start, end, targets))
    return sorted(selected)


def interpret(text, products, methods, chosen=""):
    """Return an intent. The caller owns draft expiry, price checks and fulfilment."""
    if not isinstance(text, str) or not 0 < len(text) <= 400:
        return Turn("other")
    raw = _norm(text).strip()
    command = _compact(raw)
    if CONFIRM.fullmatch(command):
        return Turn("confirm")
    if PAID.fullmatch(command):
        return Turn("paid")
    if command in {"取消", "取消下单", "取消订单", "取消选择", "不买了", "我不买了", "算了不买了"}:
        return Turn("cancel")
    raw = raw.replace("**", "").strip()
    key = _compact(raw)
    if key in MENU or MENU_QUERY.fullmatch(key):
        return Turn("menu")
    if not key or ORDER_NUMBER.search(key):
        return Turn("other")
    available = [p.key for p in products]
    if chosen not in available:
        chosen = ""
    # Explicit corrections replace the earlier choice. Questions and conditional
    # statements always stay non-binding, even if they include purchase verbs.
    if not QUESTION.search(key):
        swap = re.fullmatch(r"(?:我)?(?:不要|不用|不选|把).+?(?:换成|改成|改用|换用)(.+)", raw)
        if swap and not PAUSE.search(swap[1]):
            raw = swap[1]
            key = _compact(raw)
    items, ways = [], set()
    leftovers = []
    cursor = 0
    spans = _tokens(raw, products, methods)
    for start, end, targets in spans:
        leftovers.append(raw[cursor:start])
        cursor = end
        group = {name for kind, name in targets if kind == "product"}
        payments = {name for kind, name in targets if kind == "method"}
        if group and payments:
            return Turn("ambiguous", choices=tuple(k for k in available if k in group))
        if group:
            items.append(group)
        ways.update(payments)
    leftovers.append(raw[cursor:])
    rest = _compact("".join(leftovers))
    if (
        len(spans) == len(ways) == 1
        and "**" not in text
        and not QUESTION.search(key)
        and not PAUSE.search(key)
        and not re.search(r"[不未没假否]", key)
        and re.fullmatch(r"(?:我|我这边)?(?:已经|已|刚)?(?:用|通过|走)?", _compact(leftovers[0]))
        and PAID.fullmatch(_compact(leftovers[1]))
    ):
        return Turn("paid")
    inquiry = next(
        (
            kind
            for pattern, kind in ((WARRANTY, "warranty"), (TERMS, "terms"), (PRICE, "price"))
            if pattern.search(rest)
        ),
        "",
    )
    if not items:
        position = PRICE.sub("", rest).strip("?") if inquiry == "price" else rest
        ordinal = ORDINAL.fullmatch(position)
        if ordinal:
            number = _ordinal(ordinal[1])
            if number > len(available):
                return Turn("menu")
            items.append({available[number - 1]})
            rest = ""
    if PAUSE.search(key) and not inquiry:
        return Turn("hold")
    candidates = set().union(*items)
    if len(candidates) > 1:
        if len(items) == 1 and chosen in candidates:
            candidates = {chosen}
        else:
            return Turn("ambiguous", choices=tuple(k for k in available if k in candidates))
    item = next(iter(candidates), "")
    if inquiry:
        return Turn(inquiry, item or chosen)
    if len(ways) > 1:
        return Turn("payment_choice", item)
    if QUESTION.search(key):
        return Turn("help", item or chosen) if item or ways or HELP.search(key) else Turn("other")
    if (item or ways) and not FILLER.sub("", rest):
        return Turn("select", item, next(iter(ways), ""))
    if HELP.search(key) or key in {"继续", "好", "好的", "就这个", "可以了"}:
        return Turn("help", item or chosen)
    return Turn("other")
