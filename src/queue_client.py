"""Thin client for the Support Queue API (see /llms.txt on the queue host)."""
import time
import httpx

from . import config


class Queue:
    def __init__(self):
        self.http = httpx.Client(
            base_url=config.QUEUE,
            headers={"Authorization": f"Bearer {config.API_KEY}"},
            timeout=20,
        )

    def _req(self, method, url, **kw):
        # "Queue endpoints may answer 500 at any time": retry with backoff.
        last = None
        for attempt in range(5):
            try:
                r = self.http.request(method, url, **kw)
                if r.status_code >= 500:
                    last = r
                    time.sleep(0.5 * 2**attempt)
                    continue
                return r
            except httpx.HTTPError as e:  # network hiccup
                last = e
                time.sleep(0.5 * 2**attempt)
        raise RuntimeError(f"{method} {url} failed: {last}")

    def events(self, after=0, limit=100):
        r = self._req("GET", "/events", params={"after": after, "limit": limit})
        r.raise_for_status()
        return r.json()

    def ticket(self, ticket_id):
        r = self._req("GET", f"/tickets/{ticket_id}")
        r.raise_for_status()
        return r.json()

    def act(self, ticket_id, action, body=None, key=None):
        """action: close | reply | escalate. Idempotent per key."""
        payload = {"action": action}
        if body:
            payload["body"] = body
        r = self._req(
            "POST",
            f"/tickets/{ticket_id}/actions",
            json=payload,
            headers={"Idempotency-Key": key or f"{ticket_id}:{action}:{int(time.time())}"},
        )
        if r.status_code not in (200, 201):
            raise RuntimeError(f"action failed {r.status_code}: {r.text}")
        return r.json()

    def records(self, table, **filt):
        r = self._req("GET", f"/records/{table}", params=filt)
        if r.status_code != 200:
            return []
        return r.json().get("records", [])
