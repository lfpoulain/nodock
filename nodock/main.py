"""ASGI entry point. Application state is initialized during startup."""

import sys

import uvicorn

from nodock.web.application import create_app

app = create_app()


def run() -> None:
    from nodock.cli import COMMANDS, main

    if len(sys.argv) > 1 and (sys.argv[1] in COMMANDS or sys.argv[1] in ("-h", "--help")):
        raise SystemExit(main(sys.argv[1:]))
    settings = app.state.settings
    uvicorn.run(
        "nodock.main:app",
        host=settings.bind_host,
        port=settings.bind_port,
        proxy_headers=True,
        forwarded_allow_ips=settings.trusted_proxies,
        server_header=False,
    )


if __name__ == "__main__":
    run()
