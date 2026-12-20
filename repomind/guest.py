"""Opt-in public demo: bounded, isolated, ephemeral repository workspaces."""
from __future__ import annotations

import asyncio
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import hmac
from http.cookies import SimpleCookie, CookieError
from pathlib import Path
import secrets
import shutil
import tempfile
import time

from starlette.responses import JSONResponse
from .workspace import Workspace

guest_workspace: ContextVar[Workspace | None] = ContextVar('guest_workspace', default=None)
COOKIE = '__Host-repomind_guest'
IDLE_SECONDS = 1800
MAX_SESSIONS = 8
MAX_INFLIGHT = 8
MAX_BODY = 16 * 1024
ALIASES = {'/summary', '/search', '/graph', '/ask', '/reindex'}


@dataclass
class Guest:
    workspace: Workspace
    last_seen: float
    active: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    requests: deque = field(default_factory=deque)
    imports: deque = field(default_factory=deque)


class BodyTooLarge(Exception):
    pass


async def bounded_body(receive):
    parts = []
    size = 0
    while True:
        message = await receive()
        if message['type'] == 'http.disconnect':
            return None
        size += len(message.get('body', b''))
        if size > MAX_BODY:
            raise BodyTooLarge()
        parts.append(message)
        if not message.get('more_body', False):
            break
    iterator = iter(parts)

    async def replay():
        try:
            return next(iterator)
        except StopIteration:
            return await receive()

    return replay


def recent(queue, now, seconds):
    while queue and queue[0] <= now - seconds:
        queue.popleft()


class GuestMiddleware:
    def __init__(self, app):
        self.app = app
        self.secret = secrets.token_bytes(32)
        self.root = tempfile.TemporaryDirectory(prefix='repomind-guests-')
        self.guests: dict[str, Guest] = {}
        self.inflight = 0
        self.workers = asyncio.Semaphore(2)

    def sign(self, key):
        return hmac.new(self.secret, key.encode('ascii'), hashlib.sha256).hexdigest()

    def read_cookie(self, headers):
        try:
            jar = SimpleCookie()
            jar.load(headers.get(b'cookie', b'').decode('latin1'))
            value = jar[COOKIE].value
            key, sig = value.split('.')
            if len(key) != 48 or len(sig) != 64 or any(c not in '0123456789abcdef' for c in key + sig):
                return None
            return value if hmac.compare_digest(self.sign(key), sig) else None
        except (ValueError, KeyError, CookieError):
            return None

    def prune(self):
        now = time.monotonic()
        for key, guest in list(self.guests.items()):
            if not guest.active and now - guest.last_seen >= IDLE_SECONDS:
                del self.guests[key]
                shutil.rmtree(guest.workspace.data_dir, ignore_errors=True)

    async def sweeper(self):
        while True:
            await asyncio.sleep(60)
            self.prune()

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'lifespan':
            task = asyncio.create_task(self.sweeper())
            try:
                return await self.app(scope, receive, send)
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)

        path = scope['path']
        headers = dict(scope.get('headers', []))
        api = path == '/api' or path.startswith('/api/') or path.rstrip('/') in ALIASES
        if path in {'/api/health', '/health'} and scope['method'] == 'GET':
            return await self.app(scope, receive, send)

        async def error(status, detail, output=send):
            await JSONResponse({'detail': detail}, status_code=status,
                               headers={'Cache-Control': 'private, no-store'})(scope, receive, output)

        if api:
            origin = headers.get(b'origin')
            if (origin and origin != b'https://' + headers.get(b'host', b'')) or headers.get(b'sec-fetch-site') == b'cross-site':
                return await error(403, 'Use the RepoMind website directly.')

        cookie = self.read_cookie(headers)
        setup = cookie is None and (api or (scope['method'] == 'GET' and not path.startswith('/assets/')))
        if setup:
            key = secrets.token_hex(24)
            cookie = key + '.' + self.sign(key)

        async def wrapped_send(message):
            if message['type'] == 'http.response.start':
                response_headers = list(message.get('headers', []))
                if api or setup:
                    response_headers = [(k, v) for k, v in response_headers if k.lower() != b'cache-control']
                    response_headers.append((b'cache-control', b'private, no-store'))
                if setup:
                    response_headers.append((b'set-cookie', f'{COOKIE}={cookie}; Path=/; Secure; HttpOnly; SameSite=Lax'.encode('ascii')))
                message = {**message, 'headers': response_headers}
            await send(message)

        if not api:
            return await self.app(scope, receive, wrapped_send)

        self.prune()
        key = cookie.split('.')[0]
        guest = self.guests.get(key)
        if self.inflight >= MAX_INFLIGHT:
            return await error(503, 'RepoMind is busy. Retry shortly.', wrapped_send)
        if guest is None:
            if len(self.guests) >= MAX_SESSIONS:
                return await error(503, 'All free guest workspaces are busy. Try again later.', wrapped_send)
            guest = Guest(Workspace(Path(self.root.name) / key, guest=True), time.monotonic())
            self.guests[key] = guest

        now = time.monotonic()
        recent(guest.requests, now, 60)
        recent(guest.imports, now, 60)
        importing = path.rstrip('/') == '/api/import-github' and scope['method'] == 'POST'
        if len(guest.requests) >= 60 or guest.active >= 3 or (importing and len(guest.imports) >= 2):
            return await error(429, 'Too many requests. Please wait a minute.', wrapped_send)
        guest.requests.append(now)
        if importing:
            guest.imports.append(now)
        guest.active += 1
        self.inflight += 1
        try:
            async with guest.lock, self.workers:
                try:
                    length = int(headers.get(b'content-length', b'0'))
                    if length < 0 or length > MAX_BODY:
                        raise BodyTooLarge()
                    replay = await asyncio.wait_for(bounded_body(receive), timeout=15)
                except (BodyTooLarge, ValueError):
                    return await error(413, 'Request exceeds guest size limit.', wrapped_send)
                except asyncio.TimeoutError:
                    return await error(408, 'Request timed out.', wrapped_send)
                if replay is None:
                    return
                token = guest_workspace.set(guest.workspace)
                try:
                    await self.app(scope, replay, wrapped_send)
                finally:
                    guest_workspace.reset(token)
        finally:
            guest.last_seen = time.monotonic()
            guest.active -= 1
            self.inflight -= 1
