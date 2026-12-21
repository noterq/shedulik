"""Coalesce writes and publish only changed public snapshots."""
import asyncio
import base64
import json
import logging

import aiohttp


class Publisher:
    def __init__(self, repo, token, snapshot):
        self.repo, self.token, self.snapshot = repo, token, snapshot
        self.pending = asyncio.Event()

    def request(self):
        if self.repo and self.token:
            self.pending.set()

    async def publish(self, session):
        raw = json.dumps(self.snapshot(), ensure_ascii=False, separators=(",", ":")).encode()
        url = f"https://api.github.com/repos/{self.repo}/contents/data.json"
        body = {"message": "sync from bot", "content": base64.b64encode(raw).decode()}
        async with session.get(url) as response:
            if response.status != 404:
                response.raise_for_status()
                remote = await response.json()
                if base64.b64decode(remote.get("content") or "") == raw:
                    return
                body["sha"] = remote["sha"]
        async with session.put(url, json=body) as response:
            response.raise_for_status()

    async def run(self):
        if not self.repo or not self.token:
            return
        self.request()
        async with aiohttp.ClientSession(
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=aiohttp.ClientTimeout(total=20),
        ) as session:
            while True:
                await self.pending.wait()
                await asyncio.sleep(10)
                self.pending.clear()
                for delay in (2, 5, 15, 60):
                    try:
                        await self.publish(session)
                        break
                    except Exception:
                        logging.exception("GitHub snapshot failed")
                        await asyncio.sleep(delay)
                else:
                    self.request()


async def periodic(job, *args, interval=30):
    while True:
        try:
            await job(*args)
        except Exception:
            logging.exception("Ошибка планировщика %s", job.__name__)
        await asyncio.sleep(interval)
