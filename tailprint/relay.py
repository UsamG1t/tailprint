"""Forward only to the physical node advertised in the local Tailscale catalog."""

import http.client
import json
from urllib.parse import urlencode

from .network import hostport
from .store import Problem


def request(peer, port, actor, params=None, data=None, options=None):
    host = hostport(peer["ip"], port)
    headers = {"X-TailPrint-Actor": actor}
    path = "/api/relay/jobs"
    if params is not None:
        path += "?" + urlencode(params)
        headers.update(
            {
                "Origin": "http://" + host,
                "X-Tailprint": "1",
                "Content-Type": "application/octet-stream",
                "X-Print-Options": json.dumps(options),
            }
        )
    conn = http.client.HTTPConnection(
        peer["ip"], port, timeout=30 if data is not None else 3
    )
    try:
        conn.request(
            "POST" if data is not None else "GET", path, body=data, headers=headers
        )
        resp = conn.getresponse()
        value = json.loads(resp.read(256 * 1024))
        if resp.status >= 400:
            raise Problem(
                resp.status, str(value.get("error", "Ошибка узла печати."))[:350]
            )
        if data is None:
            if not isinstance(value, list):
                raise ValueError("history")
            return value
        if resp.status != 202 or value.get("id") != params["id"]:
            raise ValueError("confirmation")
        return value
    except (OSError, ValueError, AttributeError, http.client.HTTPException) as exc:
        raise Problem(
            502, "Связь с узлом печати прервана. Повторите с тем же номером задания."
        ) from exc
    finally:
        conn.close()
