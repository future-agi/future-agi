from channels.generic.websocket import AsyncJsonWebsocketConsumer


class EEUpgradeConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        await self.accept()
        await self.send_json(
            {
                "error": "Not available on OSS. Upgrade your plan.",
                "upgrade_required": True,
                "feature": "falcon_ai",
            }
        )
        await self.close(code=4402)

    async def receive(self, text_data=None, bytes_data=None, **kwargs):
        # The socket is closed in connect(); a frame the client sent before
        # it read the close is ignored. The inherited handler would raise on
        # a binary or non-JSON frame.
        return
