"""Door list (IN.doorList.1), served at /doors on Solution 7000 panels."""

from __future__ import annotations

from typing import Any, Dict, List

from pydantic import BaseModel, ConfigDict, Field, StrictStr
from typing_extensions import Self

from bosch_alarm_map.models.door import Door


class DoorList(BaseModel):
    """DoorList"""

    type: List[StrictStr] = Field(..., alias="@type")
    var_self: StrictStr = Field(..., alias="@self")
    list: List[Door] = Field(..., description="List of all doors")

    model_config = ConfigDict(
        populate_by_name=True,
        validate_assignment=True,
        protected_namespaces=(),
    )

    def to_dict(self) -> Dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True)

    @classmethod
    def from_dict(cls, obj: Dict[str, Any]) -> Self:
        if obj is None:
            raise ValueError("Cannot create DoorList from None")
        return cls.model_validate(obj)
