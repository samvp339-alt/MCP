"""streamable-http で動かすときの Bearer トークン認証。

MCP サーバを HTTP で公開すると、つながった人は誰でも CNC を読めてしまう。
そのため MCP_AUTH_TOKEN を設定したら、すべての HTTP 要求に Authorization: Bearer <トークン> を求める。
ローカル以外（127.0.0.1 / localhost / ::1 以外）で待ち受けるときはトークンを必須にする。

クライアント側の設定例（VS Code の .vscode/mcp.json）:
  "my-mcp-server": {"type": "http", "url": "http://<PC>:8000/mcp",
                    "headers": {"Authorization": "Bearer ${input:mcp-token}"}}
"""

from __future__ import annotations

import hmac

LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


class BearerAuth:
    """ASGI アプリを包み、HTTP 要求のトークンを確かめる（lifespan などはそのまま通す）。"""

    def __init__(self, app, token: str) -> None:
        if not token:
            raise ValueError("token が空です")
        self.app = app
        self._expected = f"Bearer {token}".encode("utf-8")

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            given = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(given, self._expected):
                body = '{"error": {"code": "UNAUTHORIZED", "message": "認証トークンが正しくありません"}}'.encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"www-authenticate", b"Bearer"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                })
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def check_http_settings(host: str, token: str | None) -> None:
    """ローカル以外で待ち受けるのにトークンがなければ ValueError。"""
    if host not in LOCAL_HOSTS and not token:
        raise ValueError(
            f"ローカル以外（{host}）で待ち受けるには MCP_AUTH_TOKEN が必要です。"
            "トークンを設定するか、MCP_HTTP_HOST を 127.0.0.1 にしてください"
        )


def protect(app, token: str | None):
    """token があれば BearerAuth で包んだアプリを、なければそのまま返す。"""
    return BearerAuth(app, token) if token else app
