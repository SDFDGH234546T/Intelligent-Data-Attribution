"""OpenAI 兼容的远程 Embedding 客户端。"""

import asyncio

import httpx

from app.shared.config.app_config import EmbeddingConfig

_MAX_RETRIES = 2
_RETRY_BACKOFF_SECONDS = (0.3, 0.8)
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class EmbeddingClient:
    """OpenAI 兼容的远程 Embedding 客户端。"""

    def __init__(
        self,
        config: EmbeddingConfig,
        *,
        trust_env: bool = False,
        max_retries: int = _MAX_RETRIES,
    ) -> None:
        """初始化远程 Embedding 客户端。"""
        self._config = config
        self._max_retries = max(0, max_retries)
        headers = {}
        if config.api_key is not None:
            headers["Authorization"] = f"Bearer {config.api_key.get_secret_value()}"
        read_timeout = min(float(config.timeout), 10.0)
        timeout = httpx.Timeout(
            connect=min(float(config.timeout), 5.0),
            read=read_timeout,
            write=read_timeout,
            pool=5.0,
        )
        self._client = httpx.AsyncClient(
            base_url=config.base_url.rstrip("/"),
            timeout=timeout,
            headers=headers,
            trust_env=trust_env,
        )

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        """生成多个文本的向量（对瞬时网络/5xx 故障做轻量退避重试）。"""
        if not texts:
            return []
        payload = {
            "model": self._config.model,
            "input": texts,
        }
        response: httpx.Response | None = None
        for attempt in range(self._max_retries + 1):
            try:
                response = await self._client.post("/embeddings", json=payload)
                if (
                    response.status_code in _RETRYABLE_STATUS_CODES
                    and attempt < self._max_retries
                ):
                    await asyncio.sleep(
                        _RETRY_BACKOFF_SECONDS[
                            min(attempt, len(_RETRY_BACKOFF_SECONDS) - 1)
                        ]
                    )
                    continue
                response.raise_for_status()
                break
            except (
                httpx.ConnectError,
                httpx.TimeoutException,
                httpx.RemoteProtocolError,
            ):
                if attempt >= self._max_retries:
                    raise
                await asyncio.sleep(
                    _RETRY_BACKOFF_SECONDS[
                        min(attempt, len(_RETRY_BACKOFF_SECONDS) - 1)
                    ]
                )

        assert response is not None
        data = response.json().get("data")
        if not isinstance(data, list):
            raise TypeError("Embedding 响应缺失 data 列表")

        embeddings: list[list[float]] = [
            item["embedding"] for item in sorted(data, key=lambda item: item["index"])
        ]

        if len(embeddings) != len(texts):
            raise ValueError(
                f"Embedding 响应数量不匹配: 期望 {len(texts)} 条，实际返回 {len(embeddings)} 条"
            )
        return embeddings

    async def close(self) -> None:
        """关闭 HTTP 客户端。"""
        await self._client.aclose()
