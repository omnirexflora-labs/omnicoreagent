"""Whether a call may be a second try at one that was lost, in other words.

A model that asks again rarely uses the same words. "Hi Ada, the drill is due
back" was lost, a person said no to sending it again, and "Hello Ada, the drill
is due back" went out with no question (the second review, 2026-12-29): only
equal arguments counted.

What gives a second try away is an argument it shares with the lost call: the
same ``to``. But forty reminders share their text and are forty pieces of work.
So an argument counts only when it is closer to the lost call's than in any call
made since that is known to be other work: one that finished, or that a person
let through. That is enough to ask a person (``may_repeat``).

It is a guess, and only good enough to ask a person. Refusing on it dropped
real work: every other month's rent, and Ben's invitation for Ada's (the last
review, 2026-12-29). Only a tool's own ``check`` knows.
"""

from __future__ import annotations

from collections.abc import Iterable
from difflib import SequenceMatcher
import re
from typing import Any

# How much of two texts has to agree before they may say the same.
_ALIKE = 0.6
# A shorter one is a name, an address or a number: the same, or another.
_A_TEXT_HAS_WORDS = 4
_COMPARED = 200
# Values looked at in one call's arguments, however deep they are.
_VALUES = 200


def likeness(lost: dict[str, Any] | None, other: dict[str, Any] | None) -> dict[str, float]:
    """How close each argument of another call comes to the lost call's: 1.0 is
    the same. Arguments that say nothing (empty, a yes or no) are left out."""
    one, two = _values(lost), _values(other)
    return {name: _alike(value, two[name]) for name, value in one.items() if name in two}


def _values(arguments: Any) -> dict[str, Any]:
    """The arguments that say something, those inside objects and lists too: a
    payment's details often come as one object."""
    found: dict[str, Any] = {}
    left = [("", arguments)]
    while left and len(found) < _VALUES:
        path, value = left.pop()
        if isinstance(value, dict):
            left += [(f"{path}.{name}", item) for name, item in value.items()]
        elif isinstance(value, (list, tuple)):
            left += [(f"{path}.{place}", item) for place, item in enumerate(value)]
        elif value not in (None, "") and not isinstance(value, bool):
            found[path] = value
    return found


def closest(found: Iterable[dict[str, float]]) -> dict[str, float]:
    """The closest that any of several calls comes, argument by argument."""
    best: dict[str, float] = {}
    for one in found:
        for name, value in one.items():
            best[name] = max(value, best.get(name, 0.0))
    return best


def may_repeat(lost: dict[str, Any] | None, now: dict[str, Any] | None, other_work: dict[str, float]) -> bool:
    return any(
        value >= _ALIKE and value > other_work.get(name, 0.0)
        for name, value in likeness(lost, now).items()
    )


def _alike(one: Any, two: Any) -> float:
    if one == two or str(one) == str(two):
        return 1.0
    if not isinstance(one, str) or not isinstance(two, str):
        return 0.0
    one, two = (re.findall(r"\w+", text.casefold())[:_COMPARED] for text in (one, two))
    if one == two:
        return 1.0 if one else 0.0
    if min(len(one), len(two)) < _A_TEXT_HAS_WORDS:
        return 0.0
    return SequenceMatcher(None, one, two, autojunk=False).ratio()
