from fastapi import FastAPI

from app import __version__
from app.api import links, ops, users
from app.core.exceptions import register_exception_handlers

app = FastAPI(title="Snip API", version=__version__)

register_exception_handlers(app)

app.include_router(ops.router)
app.include_router(users.router)
app.include_router(links.router)
# 리다이렉트 라우터(/{code})는 모든 경로를 받으므로 항상 마지막에 등록한다.
