"""Run services as real network services.

    python -m app.serve billing-mcp            # one service on its port (what each container runs)
    python -m app.serve all                    # all 8 on ports 8101-8104 and 8201-8204, talking over HTTP
Then point the API at them (make api-split, or set the *_URL variables).
"""
from __future__ import annotations

import asyncio
import os
import sys

import uvicorn

from app.mesh import SERVICES, factory


def _config(name: str) -> uvicorn.Config:
    port = int(os.getenv("PORT", SERVICES[name][1])) if len(sys.argv) > 1 and sys.argv[1] != "all" else SERVICES[name][1]
    return uvicorn.Config(factory(name)(), host=os.getenv("HOST", "0.0.0.0"), port=port, log_level="warning")


async def run_all() -> None:
    for name, (_, port, _) in SERVICES.items():  # everyone calls everyone over HTTP, like separate deploys
        os.environ.setdefault(name.upper().replace("-", "_") + "_URL", f"http://127.0.0.1:{port}")
    from app.config import get_settings

    get_settings.cache_clear()
    servers = [uvicorn.Server(_config(n)) for n in sorted(SERVICES, key=lambda n: SERVICES[n][1])]
    print("serving:", ", ".join(f"{n}:{SERVICES[n][1]}" for n in SERVICES), flush=True)
    await asyncio.gather(*(s.serve() for s in servers))


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "all"
    if target == "all":
        asyncio.run(run_all())
    elif target in SERVICES:
        uvicorn.Server(_config(target)).run()
    else:
        sys.exit(f"unknown service {target}; choose one of: all, {', '.join(SERVICES)}")
