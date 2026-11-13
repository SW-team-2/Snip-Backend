"""Ops 에이전트 HTTP 서버 (#29).

Alertmanager 알림을 받아 Claude 가 #28 MCP 도구로 원인을 분석하고 Discord 에 보고한다.
지금은 뼈대만 있다: 설정을 읽고 GET /healthz 에 응답한다.
"""

import logging
import os
import sys

import uvicorn
from fastapi import FastAPI

from snip_ops_agent.config import ConfigError, Settings

log = logging.getLogger("snip_ops_agent")


def create_app(settings: Settings) -> FastAPI:
    # 내부 전용 서비스라 API 문서 페이지(/docs, /openapi.json)는 열지 않는다.
    app = FastAPI(title="snip-ops-agent", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        settings = Settings.from_env(os.environ)
    except ConfigError as exc:
        raise SystemExit(f"설정 오류로 시작하지 않습니다:\n{exc}") from exc
    uvicorn.run(
        create_app(settings),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        proxy_headers=False,
        server_header=False,
    )


if __name__ == "__main__":
    main()
