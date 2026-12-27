"""An optional price watcher runs only when configured by the operator."""

import asyncio

from langbot_plugin.api.definition.plugin import BasePlugin
import market


class OrderDesk(BasePlugin):
    async def initialize(self):
        await super().initialize()
        self._watch_task = None
        cfg = self.get_config()
        if cfg.get("live_enabled") is True and cfg.get("monitor_prices") is True and cfg.get("price_url"):
            self._watch_task = asyncio.create_task(market.monitor(self))

    async def on_installation_revoked(self, binding):
        task = getattr(self, "_watch_task", None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
