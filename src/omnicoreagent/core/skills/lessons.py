"""Skills an agent has besides the developer's own: the lessons it learned.

They are words in the agent's memory, not files on disk, and never scripts. A run
has the ones that were kept when it began, and a practice run those and the one that
is tried. The developer's own skills come first: a lesson can't take their name.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class LearnedSkill:
    name: str
    # When it applies: what the agent sees before it reads the rest.
    description: str
    instructions: str
    version: int = 1

    @property
    def text(self) -> str:
        """Its SKILL.md."""
        return f"---\nname: {self.name}\ndescription: {self.description}\n---\n\n{self.instructions.strip()}\n"


_of_this_run: ContextVar[tuple[LearnedSkill, ...]] = ContextVar("omnicoreagent_lessons", default=())


@contextmanager
def with_lessons(lessons: Iterable[LearnedSkill]) -> Iterator[None]:
    token = _of_this_run.set(tuple(lessons))
    try:
        yield
    finally:
        _of_this_run.reset(token)


def lessons_beside(skill_manager: Any) -> dict[str, LearnedSkill]:
    """The lessons of this run, by name, without those named like a skill of the
    developer's."""
    own = getattr(skill_manager, "skills", None) or {}
    return {lesson.name: lesson for lesson in _of_this_run.get() if lesson.name not in own}


def catalog_of(lessons: dict[str, LearnedSkill]) -> str:
    return "\n".join(
        f"- name: {lesson.name}\n  description: {lesson.description}\n"
        f'  instructions: read_skill_file(skill_name="{lesson.name}", file_path="SKILL.md")'
        for lesson in lessons.values()
    )


def read_lesson(lesson: LearnedSkill, file_path: str) -> dict[str, Any]:
    if file_path.strip() != "SKILL.md":
        return {"status": "error", "message": f"'{lesson.name}' has one file, SKILL.md"}
    return {"status": "success", "data": lesson.text, "message": "File read successfully"}
