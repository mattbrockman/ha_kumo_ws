"""An in-memory Kumo Cloud: REST over an httpx mock transport and a stand-in socket."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2 as httpx

SITE = "site-1"
HOUSE, OFFICE = "SERIALHOUSE", "SERIALOFFICE"
ZONES = {HOUSE: "zone-house", OFFICE: "zone-office"}


def iso(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class FakeCloud:
    """Two units: House has a wall control and a schedule, Office has neither."""

    def __init__(self) -> None:
        self.zones = {
            HOUSE: _zone(HOUSE, "House", mhk2=True, active=True),
            OFFICE: _zone(OFFICE, "Office", mhk2=False, active=False),
        }
        self.filter = {HOUSE: True, OFFICE: False}
        self.writes: list[tuple[str, str, Any]] = []
        self.commands: list[dict[str, Any]] = []
        self.zone_reads = 0
        # path fragment -> statuses to answer, one per request; "*" repeats forever.
        self.failures: dict[tuple[str, str], list[int | str]] = {}
        # Writes that answer success without changing anything.
        self.ignore: set[str] = set()
        self.sockets: list[FakeSocket] = []
        # Hold writes ("hold" or "end") that apply but whose reply never arrives.
        self.lose_reply: list[str] = []

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def fail(self, method: str, fragment: str, *statuses: int | str) -> None:
        self.failures[(method, fragment)] = list(statuses)

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        body = json.loads(request.content) if request.content else None
        if method != "GET" and path not in ("/v3/login", "/v3/refresh"):
            self.writes.append((method, path, body))
        for (wanted, fragment), statuses in self.failures.items():
            if wanted == method and fragment in path and statuses:
                status = statuses[0]
                if status != "*":
                    statuses.pop(0)
                else:
                    status = statuses[1]
                if status:
                    return httpx.Response(int(status), json={"error": "nope"})
                break
        response = self._route(method, path, body)
        if path.endswith("/hold") and method == "POST":
            kind = "hold" if body["zones"][0]["enabled"] else "end"
            if kind in self.lose_reply:
                self.lose_reply.remove(kind)
                raise httpx.ReadTimeout("lost", request=request)
        return response

    def _route(self, method: str, path: str, body: Any) -> httpx.Response:
        if path in ("/v3/login", "/v3/refresh"):
            token = {"access": "a", "refresh": "r"}
            return httpx.Response(200, json={"id": "1", "token": token, **token})
        if path == "/v3/sites/":
            return httpx.Response(200, json=[{"id": SITE, "name": "Site"}])
        if path == f"/v3/sites/{SITE}/zones":
            self.zone_reads += 1
            return httpx.Response(200, json=list(self.zones.values()))
        if path.startswith("/v3/devices/") and method == "GET":
            serial = path.rsplit("/", 1)[1]
            adapter = self.zones[serial]["adapter"]
            return httpx.Response(
                200, json={**adapter, "displayConfig": {"filter": self.filter[serial]}}
            )
        if path == "/v3/devices/send-command":
            self.commands.append(body)
            for zone in self.zones.values():
                if zone["adapter"]["deviceSerial"] == body["deviceSerial"]:
                    zone["adapter"].update(body["commands"])
            return httpx.Response(200, json={"devices": [body["deviceSerial"]]})
        if path == f"/v4/sites/{SITE}/hold" and method == "POST":
            return self._hold(body)
        if path.endswith("/reset-filter") and method == "PATCH":
            zone_id = path.split("/")[-2]
            serial = next(s for s, z in ZONES.items() if z == zone_id)
            if "filter" not in self.ignore:
                self.filter[serial] = False
            return httpx.Response(200, json={"preferences": {}})
        return httpx.Response(404, json={})

    def _hold(self, body: Any) -> httpx.Response:
        end = body.get("endTime")
        if end is not None and not isinstance(end, int):
            return httpx.Response(400, json={"error": {"endTime": "Expected number"}})
        for item in body["zones"]:
            zone = next(z for z in self.zones.values() if z["id"] == item["id"])
            if ("hold" if item["enabled"] else "end") in self.ignore:
                continue
            if not item["enabled"]:
                zone["holdMode"].update(
                    enabled=False, holdType="permanent", endTime=iso(datetime.now(UTC))
                )
                zone["adapter"]["scheduleHoldEndTime"] = 0
                continue
            until = (
                datetime.fromtimestamp(end, UTC)
                if end is not None
                else datetime.now(UTC) + timedelta(days=36500)
            )
            zone["holdMode"].update(
                enabled=True,
                type=item["type"],
                holdType="permanent" if end is None else "until_specific_time",
                endTime=iso(until),
            )
        return httpx.Response(201, json={"holdModes": []})


def _zone(serial: str, name: str, *, mhk2: bool, active: bool) -> dict[str, Any]:
    return {
        "id": ZONES[serial],
        "name": name,
        "hasActiveSchedule": active,
        "holdMode": {
            "enabled": False,
            "type": "hold",
            "holdType": "until_next_event",
            "endTime": "2026-01-01T06:00:00.000Z",
        },
        "adapter": {
            "deviceSerial": serial,
            "hasMhk2": mhk2,
            "scheduleOwner": "adapter",
            "scheduleHoldEndTime": 0,
            "operationMode": "heat",
            "power": 1,
            "spHeat": 20,
            "spCool": 24,
            "roomTemp": 19.5,
            "connected": True,
            "timeZone": "America/New_York",
        },
    }


class FakeSocket:
    """Just enough of socketio.AsyncClient."""

    def __init__(self, cloud: FakeCloud, **_: Any) -> None:
        self.handlers: dict[str, Callable[..., Any]] = {}
        cloud.sockets.append(self)

    def on(self, event: str, handler: Callable[..., Any]) -> None:
        self.handlers[event] = handler

    async def connect(self, *_: Any, **__: Any) -> None:
        await self.handlers["connect"]()

    async def emit(self, *_: Any) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def push(self, event: str, payload: dict[str, Any]) -> None:
        if handler := self.handlers.get(event):
            await handler(payload)
