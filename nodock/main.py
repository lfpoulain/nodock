"""ASGI entry point. Application state is initialized during startup."""

import uvicorn

from nodock.web.application import create_app

app = create_app()


def run() -> None:
    settings = app.state.settings
    uvicorn.run("nodock.main:app", host=settings.bind_host, port=settings.bind_port)


if __name__ == "__main__":
    run()
