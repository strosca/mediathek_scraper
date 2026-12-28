import uvicorn

from .config import config

if __name__ == "__main__":
    uvicorn.run("app.main:app", host=config.host, port=config.port, log_config=None, proxy_headers=False,
                timeout_graceful_shutdown=5)  # a stalled client must not delay a restart
