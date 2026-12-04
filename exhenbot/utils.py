import asyncio

import httpx
from loguru import logger


async def retry_request(
    client: httpx.AsyncClient,
    *args,
    max_retries: int = 2,
    backoff_factor: float = 1.0,
    non_retryable_statuses: tuple[int, ...] = (403, 404, 412),
    **kwargs,
) -> httpx.Response:
    """Retry POST request with exponential backoff."""
    for attempt in range(max_retries + 1):
        try:
            response = await client.request(*args, **kwargs)
            response.raise_for_status()
            return response
        except (httpx.RequestError, httpx.HTTPStatusError) as e:
            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code in non_retryable_statuses:
                logger.error(f"Request failed with status code {e.response.status_code}: {e.response.text}")
                raise
            if attempt == max_retries:
                logger.error(f"Request failed after {max_retries + 1} attempts: {e}")
                raise
            wait_time = backoff_factor * (2**attempt)
            logger.warning(
                f"Request failed (attempt {attempt + 1}/{max_retries + 1}), retrying in {wait_time:.1f}s: {e}"
            )
            await asyncio.sleep(wait_time)
