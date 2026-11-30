from __future__ import annotations

import os
import uvicorn


def main() -> None:
    host = os.getenv("VIDEODUB_HOST", "127.0.0.1")
    port = int(os.getenv("VIDEODUB_PORT", "8000"))
    uvicorn.run("webapi.app:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
