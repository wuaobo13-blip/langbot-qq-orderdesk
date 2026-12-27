"""Only authenticated private OneBot events can open or fulfil an order."""

import base64
import contextlib

from langbot_plugin.api.definition.components.common.event_listener import EventListener
from langbot_plugin.api.entities import events
from langbot_plugin.api.entities.builtin.platform.message import Image, MessageChain, Plain, Quote, Source

from order_desk import Desk, QQ, connection, sensitive
import support_alert
import market


def stop(ctx):
    ctx.prevent_default()
    ctx.prevent_postorder()


class DefaultEventListener(EventListener):
    async def initialize(self):
        await super().initialize()

        @self.handler(events.GroupMessageReceived)
        async def group(ctx):
            cfg = self.get_plugin_config()
            if not cfg.get("bot_uuid") or await ctx.get_bot_uuid() != cfg["bot_uuid"]:
                return
            parts = list(ctx.event.message_chain)
            text = "".join(p.text for p in parts if isinstance(p, Plain)).strip()
            if (
                market.CONTROL.match(text)
                or sensitive(text)
                or any(
                    sensitive(str(getattr(p, "origin", "") or "")) for p in parts if isinstance(p, Quote)
                )
            ):
                stop(ctx)

        @self.handler(events.PersonMessageReceived)
        async def person(ctx):
            cfg = self.get_plugin_config()
            if not cfg.get("bot_uuid"):
                return
            event = ctx.event
            uid = str(event.sender_id)
            bot, admin = str(cfg.get("bot_qq", "")), str(cfg.get("admin_qq", ""))
            is_admin = uid == admin
            parts = list(event.message_chain)
            text = "".join(p.text for p in parts if isinstance(p, Plain)).strip()
            # A quote can contain a past delivery, even if no plain text was supplied.
            protected = (
                is_admin
                or market.CONTROL.match(text)
                or sensitive(text)
                or any(isinstance(p, Quote) for p in parts)
            )
            try:
                uuid = await ctx.get_bot_uuid()
                if uuid != cfg["bot_uuid"]:
                    return
                if protected:
                    stop(ctx)
                if cfg.get("live_enabled") is not True or not all(
                    QQ.fullmatch(x) for x in (uid, bot, admin)
                ):
                    return
                if (
                    bot == admin
                    or uid == bot
                    or uid != str(event.launcher_id)
                    or uid != str(event.message_event.sender.id)
                ):
                    return
                if any(not isinstance(x, (Plain, Source, Quote)) for x in parts) and (
                    is_admin or not support_alert.reason(text)
                ):
                    if protected:
                        stop(ctx)
                    return
                sources = [x for x in parts if isinstance(x, Source)]
                quotes = [x for x in parts if isinstance(x, Quote)]
                if len(sources) != 1 or len(quotes) > 1 or (quotes and quotes[0].id is None):
                    stop(ctx)
                    return
                info = await self.plugin.get_bot_info(uuid)
                actual = str((info.get("adapter_runtime_values") or {}).get("bot_account_id") or "")
                if info.get("adapter") != "onebot-v11" or bot != actual:
                    stop(ctx)
                    return

                async def send(to, body, png=None):
                    if not QQ.fullmatch(to) or to == bot:
                        raise ValueError("Invalid recipient")
                    chain = [Plain(text=body)]
                    if png is not None:
                        chain.append(Image(base64=base64.b64encode(png).decode("ascii")))
                    result = await self.plugin.send_message(
                        bot_uuid=uuid,
                        target_type="person",
                        target_id=to,
                        message_chain=MessageChain(chain),
                        timeout=20,
                    )
                    mid = (
                        result.get("message_id")
                        if isinstance(result, dict)
                        else getattr(result, "message_id", None)
                    )
                    if mid in ("", None, -1, "-1"):
                        raise RuntimeError("Missing OneBot message receipt")
                    return str(mid)

                with connection(cfg) as db:
                    service = Desk(cfg, db, send, uid, event.message_event.sender.nickname)
                    handled = await service.handle(
                        str(sources[0].id), text, quotes[0].id if quotes else None
                    )
                if handled:
                    stop(ctx)
            except Exception:
                # Neither a private delivery command nor a transport exception should be echoed to a model.
                stop(ctx)
                with contextlib.suppress(Exception):
                    await ctx.reply(
                        MessageChain([Plain(text="订单处理遇到问题，请先查订单状态，勿重复付款或发卡。")])
                    )
