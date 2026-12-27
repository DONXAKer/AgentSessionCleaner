from __future__ import annotations

import secrets
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware


class LocalAuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, token: str):
        super().__init__(app)
        self.token = token

    async def dispatch(self, request: Request, call_next):
        host = request.headers.get("host", "").split(":")[0]
        if host not in {"127.0.0.1", "localhost", "[::1]", "::1"}:
            return JSONResponse({"detail": "Недопустимый Host"}, status_code=403)
        if request.url.path.startswith("/api/"):
            supplied = request.headers.get("x-cleaner-token", "")
            if not secrets.compare_digest(supplied, self.token):
                return JSONResponse({"detail": "Неверный токен доступа"}, status_code=401)
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                origin = request.headers.get("origin")
                if origin:
                    parsed = urlsplit(origin)
                    if parsed.scheme != "http" or parsed.netloc != request.headers.get("host"):
                        return JSONResponse({"detail": "Недопустимый Origin"}, status_code=403)
        return await call_next(request)
