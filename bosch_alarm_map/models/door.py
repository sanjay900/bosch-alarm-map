"""Door resource (IN.door.1).

Not part of the MAP REST-API spec: Solution 7000 panels serve it at /doors.
Example:
  {"@type": ["IN.door.1"], "@self": "/00.01.door.1", "opState": "OK",
   "name": "Door 1 Name", "enabled": false, "state": "Not In Use"}
"""

from __future__ import annotations

from typing import Any, Dict, List

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr
from typing_extensions import Self

from bosch_alarm_map.models.device_op_state import DeviceOpState
from bosch_alarm_map.utils import Observable


class Door(BaseModel):
    """Door"""

    _status_observer: Observable = Observable()
    type: List[StrictStr] = Field(..., alias="@type")
    var_self: StrictStr = Field(..., alias="@self")
    name: StrictStr = Field(..., description="Door name")
    op_state: DeviceOpState = Field(..., alias="opState")
    enabled: StrictBool = Field(
        ..., description="True if door is currently enabled, otherwise false."
    )
    state: StrictStr = Field(
        ..., description="Door state as text, e.g. 'Not In Use'"
    )

    model_config = ConfigDict(
        populate_by_name=True,
        validate_assignment=True,
        protected_namespaces=(),
    )

    @property
    def status_observer(self) -> Observable:
        """Get the status observer."""
        return self._status_observer

    def to_dict(self) -> Dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True)

    @classmethod
    def from_dict(cls, obj: Dict[str, Any]) -> Self:
        if obj is None:
            raise ValueError("Cannot create Door from None")
        return cls.model_validate(obj)
