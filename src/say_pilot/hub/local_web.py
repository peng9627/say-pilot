"""按需启停 Hub 的本地网页入口。"""

from __future__ import annotations

import threading
from typing import Any, Callable


class LocalWebService:
    """管理一个可重复启停的 HubWebServer 实例。"""

    def __init__(
        self,
        hub: Any,
        *,
        server_factory: Callable[[Any, Any], Any] | None = None,
    ) -> None:
        self.hub = hub
        self._cfg = getattr(hub, "cfg", None)
        self._server_factory = server_factory
        self._server: Any | None = None
        self._lock = threading.Lock()
        self._running = False
        self._url = ""
        self._error = ""

    @property
    def cfg(self) -> Any:
        return getattr(self.hub, "cfg", None) or self._cfg

    @property
    def configured(self) -> bool:
        raw = getattr(self.cfg, "web_users", "")
        return bool(str(raw or "").strip())

    @property
    def running(self) -> bool:
        return self._running

    @property
    def url(self) -> str:
        return self._url

    @property
    def error(self) -> str:
        return self._error

    def start(self) -> str:
        with self._lock:
            if self._running:
                return self._url
            try:
                server = self._server
                if server is None:
                    factory = self._server_factory
                    if factory is None:
                        from .web import HubWebServer

                        factory = HubWebServer
                    server = factory(self.hub, self.cfg)
                    # 构造器成功时监听器已经注册；保留实例用于端口占用后的重试。
                    self._server = server
                server.start()
                self._url = str(server.url)
                self._running = True
                self._error = ""
                return self._url
            except Exception as exc:  # noqa: BLE001 - 记录错误并让界面展示原因
                self._error = str(exc) or type(exc).__name__
                raise

    def stop(self) -> None:
        with self._lock:
            server = self._server
            try:
                if server is not None:
                    server.stop()
            except Exception as exc:  # noqa: BLE001 - 记录错误后交给调用方展示
                self._error = str(exc) or type(exc).__name__
                if self._running:
                    raise
            else:
                self._error = ""
            finally:
                self._running = False
                self._url = ""
                self._server = None


__all__ = ["LocalWebService"]
