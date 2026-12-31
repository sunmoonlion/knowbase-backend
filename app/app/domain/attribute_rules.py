"""Typed statements about material attributes, shared by writes and search."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

Code = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")]
Label = Annotated[str, Field(min_length=1, max_length=100)]
Operator = Literal["equal", "includes", "substring"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class Option(_Strict):
    code: Code
    label: Label


class Attribute(_Strict):
    code: Code
    label: Label
    applies_to: Code
    operator: Operator
    max_items: int = Field(default=1, strict=True, ge=1, le=100)
    max_text: int = Field(default=100, strict=True, ge=1, le=256)
    choices: tuple[Option, ...] = ()

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.operator == "includes") != (self.max_items > 1):
            raise ValueError("list membership requires a multivalued field")
        if self.choices and self.operator == "substring":
            raise ValueError("cannot search a code by substring")
        if len({x.code for x in self.choices}) != len(self.choices) or len(
            {x.label for x in self.choices}
        ) != len(self.choices):
            raise ValueError("duplicate attribute choice")
        return self

    def value(self, raw: object) -> str:
        if not isinstance(raw, str) or not raw.strip() or len(raw) > self.max_text:
            raise ValueError(f"invalid value for {self.code}")
        if self.choices and not any(choice.code == raw for choice in self.choices):
            raise ValueError(f"unknown choice for {self.code}")
        return raw

    def check(self, raw: object) -> None:
        if self.operator != "includes":
            self.value(raw)
            return
        if not isinstance(raw, list) or not 0 < len(raw) <= self.max_items:
            raise ValueError(f"expected a list for {self.code}")
        if len({self.value(x).strip() for x in raw}) != len(raw):
            raise ValueError(f"duplicate values for {self.code}")


class AttributeFilter(_Strict):
    revision: int = Field(strict=True, gt=0)
    values: dict[Code, Label] = Field(min_length=1, max_length=32)


@dataclass(frozen=True)
class Predicate:
    field: str
    operator: Operator
    value: str

    def accepts(self, attributes: Mapping[str, object]) -> bool:
        fact = attributes.get(self.field)
        match self.operator:
            case "equal":
                return fact == self.value
            case "includes":
                return isinstance(fact, list) and self.value in fact
            case "substring":
                return isinstance(fact, str) and self.value.lower() in fact.lower()


def applicable(
    rules: Mapping[str, Attribute], group: str | None, field: str
) -> Attribute:
    rule = rules.get(field)
    if not rule or group != rule.applies_to:
        raise ValueError(f"{field} is not applicable")
    return rule


def predicates(
    rules: Mapping[str, Attribute],
    group: str | None,
    values: Mapping[str, str],
    *,
    closed_only: bool = False,
) -> tuple[Predicate, ...]:
    result = []
    for field, value in values.items():
        rule = applicable(rules, group, field)
        if closed_only and not rule.choices:
            raise ValueError(f"{field} is not a closed choice")
        result.append(Predicate(field, rule.operator, rule.value(value)))
    return tuple(result)
