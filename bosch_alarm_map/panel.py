from aiohttp import (
    ClientError,
    ClientHandlerType,
    ClientResponseError,
    ClientRequest,
    ClientSession,
    ClientResponse,
    DigestAuthMiddleware,
    ClientTimeout,
)
import asyncio
import logging
import time
from enum import Enum
import json
from dataclasses import dataclass
import dataclasses
from bosch_alarm_map.models.area_list import AreaList, Area
from bosch_alarm_map.models.point_list import PointList, Point
from bosch_alarm_map.models.output_list import OutputList, Output
from bosch_alarm_map.models.door_list import DoorList, Door
from bosch_alarm_map.models.desc import Desc
from bosch_alarm_map.models.devices_list import Device, DevicesList
from bosch_alarm_map.utils import Observable


class ArmCommand(str, Enum):
    DISARM = "DISARM"
    ARM = "ARM"


class ExitDelay(str, Enum):
    EXTENDED = "EXTENDED"
    ZERO = "ZERO"


class DoorControl(str, Enum):
    OPERATE = "operate"  # momentary unlock
    LOCK = "lock"
    UNLOCK = "unlock"


class SubscriptionEventType(str, Enum):
    CHANGED = ("CHANGED",)
    CREATED = ("CREATED",)
    DELETED = "DELETED"


@dataclass
class SubscriptionProperties:
    urls: list[str]
    eventType: list[SubscriptionEventType]


# The panel's API docs require requests to be serialized, with at least 1 second
# between the last response and the next request.
REQUEST_INTERVAL = 1.0
# The panel's API docs require a 60 second pause after error responses.
ERROR_BACKOFF = 60.0

_LOGGER = logging.getLogger(__name__)


class Panel:
    # Track the last response time per host so back-to-back Panel instances
    # (e.g. config flow validation followed immediately by setup) still honour
    # REQUEST_INTERVAL.
    _last_response_by_host: dict[str, float] = {}

    def __init__(self, host, username, password, session: ClientSession):
        self.digest_auth = DigestAuthMiddleware(login=username, password=password)
        self.host = host.rstrip("/")
        self.session = session
        self.modelName = None
        self.areas: dict[int, Area] = {}
        self.points: dict[int, Point] = {}
        self.outputs: dict[int, Output] = {}
        self.doors: dict[int, Door] = {}
        self.response: ClientResponse | None = None
        self.connection_status_observer = Observable()
        self.description: Desc | None = None
        self._resources: dict[str, Area | Output | Point | Door] = {}
        self._request_lock = asyncio.Lock()
        self._middlewares = (self.digest_auth, self._throttle_middleware)

    async def _throttle_middleware(
        self, request: ClientRequest, handler: ClientHandlerType
    ) -> ClientResponse:
        """Enforce REQUEST_INTERVAL before every wire request.

        Placed after DigestAuthMiddleware so the unauthenticated 401 challenge
        and its authenticated retry are also spaced by REQUEST_INTERVAL.
        """
        last_response = self._last_response_by_host.get(self.host, 0.0)
        wait = last_response + REQUEST_INTERVAL - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            resp = await handler(request)
        finally:
            self._last_response_by_host[self.host] = time.monotonic()
        if resp.status == 401:
            # Drain the 401 response so its connection returns to the pool
            # before DigestAuthMiddleware sends the authenticated retry.
            await resp.read()
            self._last_response_by_host[self.host] = time.monotonic()
        return resp

    def connected(self) -> bool:
        return self.response is not None and not self.response.closed

    async def _get(self, path):
        path = path.removeprefix("/")
        async with self._request_lock, self.session.get(
            url=f"{self.host}/{path}",
            middlewares=self._middlewares,
        ) as resp:
            try:
                resp.raise_for_status()
                return await resp.json(content_type=None)
            finally:
                self._last_response_by_host[self.host] = time.monotonic()

    async def _post(self, path, body):
        path = path.removeprefix("/")
        async with self._request_lock, self.session.post(
            url=f"{self.host}/{path}",
            middlewares=self._middlewares,
            json=body,
        ) as resp:
            try:
                resp.raise_for_status()
                return json.loads((await resp.text()).replace("\0", ""))
            finally:
                self._last_response_by_host[self.host] = time.monotonic()

    async def describe(self) -> Desc:
        return Desc.from_dict(await self._get("desc"))

    async def load(self):
        self.description = await self.describe()
        for area in await self._load_areas():
            self.areas[len(self.areas) + 1] = area
        for output in await self._load_outputs():
            self.outputs[len(self.outputs) + 1] = output
        for point in await self._load_points():
            self.points[len(self.points) + 1] = point
        for door in await self._load_doors():
            self.doors[len(self.doors) + 1] = door
        self._resources = {
            r.var_self: r
            for r in (
                *self.areas.values(),
                *self.outputs.values(),
                *self.points.values(),
                *self.doors.values(),
            )
        }

    async def _load_outputs(self):
        return OutputList.from_dict(await self._get("outputs")).list

    async def _load_areas(self):
        return AreaList.from_dict(await self._get("areas")).list

    async def _load_points(self):
        return PointList.from_dict(await self._get("points")).list

    async def _load_doors(self):
        # /doors only exists on newer panel firmware.
        try:
            return DoorList.from_dict(await self._get("doors")).list
        except ClientResponseError as err:
            if err.status == 404:
                return []
            raise

    async def arm(
        self, cmd: ArmCommand, area: Area, bypassOffNormal: bool, exitDelay: ExitDelay
    ):
        return await self._post(
            area.var_self,
            {
                "@cmd": cmd.name,
                "bypassOffNormalDevices": bypassOffNormal,
                "exitDelay": exitDelay,
            },
        )

    async def set_output_state(self, output: Output, state: bool):
        return await self._post(
            output.var_self,
            {"@cmd": "ON" if state else "OFF"},
        )

    async def control_door(self, door: Door, control: DoorControl):
        return await self._post(door.var_self, {"control": control.value})

    def _process_event(self, data: dict):
        """Apply a CHANGED event to the matching area, point, output or door.

        Event payloads look like:
          {"type": "CHANGED", "props": "armed",
           "evt": {"@type": "IN.area.1", "@self": "/00.01.area.1", "armed": true}}
        Event names ("Armed By User ", "Zone Alarm", ...) are not used: they are
        inconsistently formatted and the evt body already says what changed.
        """
        evt = data.get("evt")
        if data.get("type") != "CHANGED" or not isinstance(evt, dict):
            return
        resource = self._resources.get(evt.get("@self"))
        if resource is None:
            return
        # Match event keys to model fields by name or alias, ignoring case
        # (outputs report "ON" while the model field is "on").
        fields = {}
        for name, info in type(resource).model_fields.items():
            fields[name.lower()] = name
            if info.alias:
                fields[info.alias.lower()] = name
        values = {}
        for key, value in evt.items():
            if key.startswith("@"):
                continue
            name = fields.get(key.lower())
            if name is not None:
                values[name] = value
        self._apply_changes(resource, values)

    def _apply_changes(self, resource: Area | Output | Point | Door, values: dict):
        """Set changed fields on a model in place and notify its observers.

        Models are updated rather than replaced so that observers attached by
        consumers stay attached.
        """
        changed = set()
        for name, value in values.items():
            if getattr(resource, name) != value:
                setattr(resource, name, value)
                changed.add(name)
        if not changed:
            return
        resource.status_observer._notify()
        if isinstance(resource, Area):
            if changed & {"ready_to_arm", "ready_to_disarm"}:
                resource.ready_observer._notify()
            if "incs" in changed:
                resource.alarm_observer._notify()

    async def refresh(self):
        """Re-read areas, outputs, points and doors and apply any differences.

        Used after the event stream reconnects, to catch changes that
        happened while it was down.
        """
        for loader in (
            self._load_areas,
            self._load_outputs,
            self._load_points,
            self._load_doors,
        ):
            for fresh in await loader():
                resource = self._resources.get(fresh.var_self)
                if resource is None:
                    continue
                self._apply_changes(
                    resource,
                    {name: getattr(fresh, name) for name in type(fresh).model_fields},
                )

    async def _refresh_after_reconnect(self):
        try:
            await self.refresh()
        except (ClientError, asyncio.TimeoutError, ValueError) as err:
            _LOGGER.warning("Refresh after reconnect failed: %s", err)

    async def subscribe_to_events(self):
        """Keep an event stream open, reconnecting whenever it ends.

        The panel closes /subStream on its own after a few minutes, so a
        single subscription is not enough. Runs until cancelled.
        """
        reconnecting = False
        while True:
            delay = 0.0
            try:
                await self._subscribe(
                    300,
                    50,
                    [SubscriptionProperties(["*"], [SubscriptionEventType.CHANGED])],
                    refresh=reconnecting,
                )
            except (ClientError, asyncio.TimeoutError) as err:
                _LOGGER.warning("Event stream failed, retrying: %s", err)
                delay = ERROR_BACKOFF
            reconnecting = True
            self.connection_status_observer._notify()
            # _subscribe's throttle already enforces REQUEST_INTERVAL.
            await asyncio.sleep(delay)

    async def _subscribe(
        self,
        lease_time: int,
        buffer_size: int,
        properties: list[SubscriptionProperties],
        refresh: bool = False,
    ):
        body = {
            "@cmd": "SUBSCRIBE",
            "leaseTime": lease_time,
            "bufferSize": buffer_size,
            "subscriptions": [dataclasses.asdict(x) for x in properties],
        }
        # Only the connect is serialized; once the stream is open, other
        # requests may run alongside it.
        async with self._request_lock:
            resp = await self.session.post(
                url=f"{self.host}/subStream",
                middlewares=self._middlewares,
                json=body,
                timeout=ClientTimeout(total=None, sock_read=None),
            )
        async with resp:
            resp.raise_for_status()
            self.response = resp
            self.connection_status_observer._notify()
            # Refresh only once the stream is open, so nothing that changes
            # during the refresh is missed.
            refresh_task = (
                asyncio.create_task(self._refresh_after_reconnect())
                if refresh
                else None
            )
            try:
                await self._read_events(resp)
            finally:
                if refresh_task is not None:
                    refresh_task.cancel()
                resp.close()

    async def _read_events(self, resp: ClientResponse):
        data = {}
        async for raw in resp.content:
            line = raw.decode("utf-8").rstrip("\r\n")
            if line.startswith(":"):
                # comment line
                continue
            if line == "":
                if isinstance(data.get("data"), dict):
                    self._process_event(data["data"])
                data = {}
                continue
            if ":" in line:
                field, value = line.split(":", 1)
                try:
                    data[field] = json.loads(value.strip())
                except json.JSONDecodeError:
                    data[field] = value.strip()
