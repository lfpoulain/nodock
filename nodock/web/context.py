"""Request dependencies and instance-local state shared by route groups."""

from fastapi import FastAPI, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nodock.config import Settings


async def get_db(request: Request):
    async with request.app.state.session_factory() as db:
        yield db


class WebContext:
    def __init__(self, app: FastAPI):
        self.app = app

    @property
    def settings(self) -> Settings:
        return self.app.state.settings

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        return self.app.state.session_factory

    @property
    def templates(self) -> Jinja2Templates:
        return self.app.state.templates
