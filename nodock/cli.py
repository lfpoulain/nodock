"""Recovery commands run on the server: `nodock disable-2fa` and `nodock reset-password`.

Run them as the NoDock user with its NODOCK_HOME, e.g.
`sudo -u nodock NODOCK_HOME=/opt/nodock /opt/nodock/venv/bin/nodock disable-2fa`.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys

from nodock.config import get_settings
from nodock.database import create_engine, create_session_factory, init_db
from nodock.security import MIN_ADMIN_PASSWORD_LENGTH, disable_totp, reset_admin_password, rotate_session_key

COMMANDS = ("disable-2fa", "reset-password")


async def _with_db(action) -> None:
    settings = get_settings()
    engine = create_engine(settings)
    try:
        await init_db(engine)
        async with create_session_factory(engine)() as db:
            await action(db)
    finally:
        await engine.dispose()
    # Whoever held a session (or the lost phone) is signed out.
    rotate_session_key(settings)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="nodock", description="Commandes de secours NoDock.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("disable-2fa", help="Desactive la double authentification du compte admin.")
    sub.add_parser("reset-password", help="Remplace le mot de passe admin (saisi au clavier).")
    args = parser.parse_args(argv)

    if args.command == "disable-2fa":
        asyncio.run(_with_db(lambda db: disable_totp(db)))
        print("Double authentification desactivee. Toutes les sessions sont deconnectees.")
        return 0

    password = getpass.getpass("Nouveau mot de passe admin: ")
    if len(password) < MIN_ADMIN_PASSWORD_LENGTH:
        print(f"Au moins {MIN_ADMIN_PASSWORD_LENGTH} caracteres.", file=sys.stderr)
        return 1
    if getpass.getpass("Confirmer: ") != password:
        print("Les deux saisies sont differentes.", file=sys.stderr)
        return 1
    asyncio.run(_with_db(lambda db: reset_admin_password(db, password)))
    print("Mot de passe admin remplace. Toutes les sessions sont deconnectees.")
    return 0
