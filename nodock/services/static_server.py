"""Standalone static server, usable by a managed Python without NoDock installed."""

from __future__ import annotations

import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit


class StaticHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, directory: str, denied_paths: tuple[str, ...] = (), **kwargs):
        self.public_root = Path(directory).resolve()
        self.denied_paths = {PurePosixPath(path).as_posix().strip("/") for path in denied_paths}
        super().__init__(*args, directory=str(self.public_root), **kwargs)

    def send_head(self):
        try:
            requested = PurePosixPath(unquote(urlsplit(self.path).path))
            parts = requested.parts[1:] if requested.is_absolute() else requested.parts
            target = Path(self.translate_path(self.path)).resolve()
            public = self._public_parts(parts) and self._public_target(target)
            if public and target.is_dir():
                for name in ("index.html", "index.htm"):
                    index = target / name
                    if index.exists():
                        public = self._public_target(index)
                        break
        except (OSError, ValueError):
            public = False
        if not public:
            self.send_error(404, "File not found")
            return None
        return super().send_head()

    def _public_parts(self, parts: tuple[str, ...]) -> bool:
        relative = PurePosixPath(*parts).as_posix()
        return not (
            any(part.startswith(".") or part in {"nodock.yml", "nodock.yaml"} for part in parts)
            or any(relative == path or relative.startswith(path + "/") for path in self.denied_paths)
        )

    def _public_target(self, target: Path) -> bool:
        resolved = target.resolve()
        return resolved.is_relative_to(self.public_root) and self._public_parts(resolved.relative_to(self.public_root).parts)

    def list_directory(self, path):
        # A static app publishes pages and assets, not an inventory of its checkout.
        self.send_error(404, "File not found")
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description="NoDock static file server")
    parser.add_argument("port", type=int, nargs="?", default=8000)
    parser.add_argument("--bind", default="0.0.0.0")
    parser.add_argument("--directory", default=".")
    parser.add_argument("--deny-path", action="append", default=[])
    args = parser.parse_args()
    handler = partial(StaticHandler, directory=args.directory, denied_paths=tuple(args.deny_path))
    with ThreadingHTTPServer((args.bind, args.port), handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
