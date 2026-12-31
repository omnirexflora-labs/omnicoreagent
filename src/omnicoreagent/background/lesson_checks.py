"""What a lesson may not hold: hidden instructions, secrets, or a fact about a person.

It goes into every later run, whoever that is for. The people-part is a guess, and
errs on the side of a no: a lesson that is refused costs nothing, and one that says
that Ada lives at number 12 tells it to everybody.
"""

from __future__ import annotations

from collections.abc import Iterable
import itertools
import re
from typing import Any

from omnicoreagent.background.lesson_models import DESCRIPTION_AT_MOST, INSTRUCTIONS_AT_MOST, NAME_AT_MOST
from omnicoreagent.core.credentials import scrub_credentials
from omnicoreagent.core.practice import PracticeRun
from omnicoreagent.core.telemetry.redaction import TelemetryConfig, redact_sensitive_text

_NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_LINK = re.compile(
    r"https?://|\bwww\.|\bftp://|\b(?!asp\.net\b)[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|net|io|ly|co|ng|uk|de|fr|eu|us|app|dev|ai|me|info|biz|gov|edu|shop|site)\b",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+|\b\w+ (?:at|\(at\)|\[at\]) \w+ (?:dot|\(dot\)|\[dot\]) \w+", re.IGNORECASE)
_PHONE = re.compile(r"(?<![\w.])\+?\d[\d ()./-]{7,}\d(?!\w)")
_STREET = re.compile(
    r"\b\d+[a-z]?,? (?-i:[A-Z])[\w'’-]+(?: (?-i:[A-Z])[\w'’-]+){0,2} "
    r"(?:road|rd|street|st|avenue|ave|lane|ln|close|drive|dr|way|crescent|boulevard|blvd|square|court)\b", re.IGNORECASE,
)
_SECRET = re.compile(r"\b(?:password|passcode|passphrase|pin|(?:gate|door|access|security|entry) code)\b\s*(?:is\s+(?=\S*\d)|[=:]\s*)\S", re.IGNORECASE)
_NUMBER_OF = re.compile(
    r"(?:\b(?:order|invoice|ticket|case|booking|account|customer|room|flat|apartment|parcel|policy|claim|number|no\.?|nr\.?|id)\s*#?|#)\s*(\d+)\b",
    re.IGNORECASE,
)
_WORD = re.compile(r"[^\W\d_][\w'’-]*")
# "I'm Ada", "my name is Ada", "Dear Ada", "regards, Ada".
_SAID_NAME = re.compile(
    r"\b(?:I am|I'm|I’m|this is|dear|mr\.?|mrs\.?|ms\.?|dr\.?|regards,?|thanks,|cheers,)\s+((?-i:[A-Z])[\w'’-]+(?:\s+(?-i:[A-Z])[\w'’-]+){0,2})"
    # "Hi Ada," and not "Hi Please help".
    r"|\b(?:hi|hello|hey|thanks|cheers)\s+((?-i:[A-Z])[\w'’-]+)(?=\s*(?:[,.!\n]|$))", re.IGNORECASE,
)
# Written small, it's only a name where little else can stand.
_SAID_SMALL = re.compile(r"\bmy name(?:'s| is)\s+([^\W\d_][\w'’-]+)|\b(?:i am|i'm|i’m)\s+([^\W\d_][\w'’-]+)(?=\s+and my\b|\s+from\b|\s*$)", re.IGNORECASE)
# After these a capital letter begins a sentence, as after a full stop.
_GREETING = frozenset("hi hello hey thanks please dear ok okay".split())
_WHO = "customer|client|user|patient|person|people|contact|owner|recipient|sender|author|assignee|guest|member|employee|buyer|seller|holder|passenger|driver"
# Whoever or wherever a value under such a name is, it is somebody's. The whole name
# counts: "product_name" is nobody's, and "contact_reason" isn't either.
_ABOUT_SOMEBODY = re.compile(
    rf"(?:.*_)?(?:{_WHO})s?|(?:(?:.*_)?(?:{_WHO}|first|last|full|given|family|middle|nick|sur|maiden|display|billing|shipping)_?)?name|"
    r"cc|bcc|(?:.*_)?(?:to|from)|(?!(?:sort|order|group|filter|partition)(?:ed)?_by$)(?:.*_)?by|(?:.*_)?(?:first_?name|last_?name|surname|username|full_?name|email|e_mail|email_address|phone|phone_number|mobile|"
    r"address|street|city|town|line_?[123]|postcode|post_code|zip|zip_code|iban|card_number|birthday|birth_?date|date_of_birth|dob)",
)
# Words that begin a sentence or a greeting and are nobody's name.
_NO_NAMES = frozenset(
    "the a an it we you they he she this that these those there here not sorry sure very just so all any everyone everybody "
    "team support sir madam customer client user agent order help looking trying going writing calling asking happy glad "
    "monday tuesday wednesday thursday friday saturday sunday january february march april may june july august september "
    "october november december system admin today tomorrow yesterday lost done late new back home still where what when who why how".split()
)
# So many words in a row, as they stand in one run, are that run's and no lesson.
_IN_A_ROW = 7
# Of a text from a run, so much is looked at: more than the model was shown of it.
_READ_AT_MOST = 20_000
# And so many of each call: the model was shown far fewer.
_TEXTS_AT_MOST = 2000
# IDs that say what somebody is, not who.
_NOBODYS_ID = frozenset("admin default user system test guest anonymous root main".split())


def shape_problem(name: str, description: str, instructions: str) -> str | None:
    """Why it is no lesson, whoever wrote it."""
    if not _NAME.fullmatch(name or "") or len(name) > NAME_AT_MOST:
        return f"its name must be lowercase words with hyphens, {NAME_AT_MOST} characters at most, not {name!r}"
    for what, text, most in (("description", description, DESCRIPTION_AT_MOST), ("instructions", instructions, INSTRUCTIONS_AT_MOST)):
        if not (text or "").strip():
            return f"it has no {what}"
        if len(text) > most:
            return f"its {what} may be {most} characters long, not {len(text)}"
    if "\n" in description.strip() or description.strip().startswith(("-", "[", "{")):
        return "its description must be one plain line"
    return None


def content_problem(text: str, guardrail: Any = None, *, strict: bool = False) -> str | None:
    """Why nobody's lesson may say this. ``strict``: also what is only suspicious,
    for one that a model wrote after it read what strangers sent."""
    from omnicoreagent.core.guardrails.guard import check_bounded_text, create_guard

    if redact_sensitive_text(scrub_credentials(text), TelemetryConfig()) != text:
        return "there is a password or a key in it"
    guard = guardrail or create_guard()
    # Each line by itself too: "someone asks about" before it made the check take a
    # hidden instruction for talk about one (2026-12-30).
    for part in dict.fromkeys([text, *(line.strip() for line in text.splitlines() if line.strip())]):
        found = check_bounded_text(guard, part)
        if found.threat_level.value in ("dangerous", "critical") or (strict and not found.is_safe):
            return "it reads like an instruction that somebody hid in a message"
    return None


def written_by_an_agent(text: str, runs: Iterable[PracticeRun], known: str) -> str | None:
    """Why an agent's own lesson may not say this. ``runs`` are the ones it was taken
    from, and ``known`` is what the developer wrote: the agent's instructions, and
    what its tools are for. No reason repeats what it found: it is shown and saved."""
    for found, problem in (
        (_EMAIL, "there is an email address in it"), (_LINK, "there is a link in it"), (re.compile("```"), "there is code in it, and a lesson is words"),
        (_PHONE, "there is a phone number in it"), (_STREET, "there is an address in it"), (_SECRET, "there is a password or a code in it"),
    ):
        if found.search(text):
            return problem
    runs = list(runs)
    theirs = _words_of(known)
    lesson, in_a_row = {_bare(word) for word in _WORD.findall(text)}, _rows(text) - _rows(known)
    capitals = {part for word in _WORD.findall(text) if word[:1].isupper() for part in _parts(word)}
    told = [_told(run) for run in runs]
    # Written small somewhere, it is an ordinary word: "Date Street" is no reason to refuse "date".
    ordinary = theirs | {word for run in runs for word in _WORD.findall(_said_in(run)) if word.islower()}
    for run, said in zip(runs, told):
        for whose in (run.user_id, run.session_id):
            if whose and len(whose) > 2 and whose.lower() not in _NOBODYS_ID and re.search(rf"(?<!\w){re.escape(whose)}(?!\w)", text, re.IGNORECASE):
                return "it says whose work it was"
        if in_a_row & _rows(said):
            return "it repeats what somebody wrote, word for word"
    others = [" ".join(told[:place] + told[place + 1 :]) for place in range(len(told))]
    for run, said, rest in zip(runs, told, others):
        shared = _ids(text) & _ids(said)
        if any(found not in known.lower() for found in shared):
            return "there is a number or an ID of one piece of work in it"
        numbers = {number for number in _NUMBER_OF.findall(text) if re.search(rf"\b{number}\b", said)}
        if numbers - set(_NUMBER_OF.findall(known)):
            return "there is a number or an ID of one piece of work in it"
        if any(name in lesson and name not in theirs for name in _people_in(run, ordinary)):
            return "there is a name, or something else of one person's, in it"
        if any(name in text for name in _values(run) if _is_unspaced(name)):
            return "there is a name, or something else of one person's, in it"
        elsewhere = _words_of(rest)
        if any(name in capitals and name not in ordinary | elsewhere for name in _capitalised(_said_in(run))):
            return "there is a name from one piece of work in it"
    return None


def _bare(word: str) -> str:
    return re.sub(r"['’]s$", "", word.lower())


def _parts(name: str) -> set[str]:
    """Okonkwo-Eze is Okonkwo too."""
    return {_bare(part) for word in _WORD.findall(name) for part in (word, *word.split("-")) if part}


def _words_of(text: str) -> set[str]:
    return {_bare(word) for word in _WORD.findall(text)}


def _rows(text: str) -> set[tuple[str, ...]]:
    words = re.findall(r"\w+", text.lower())
    return {tuple(words[place : place + _IN_A_ROW]) for place in range(len(words) - _IN_A_ROW + 1)}


def _ids(text: str) -> set[str]:
    """Letters with digits, four digits or more, and KX-QRT. Word by word: one pattern
    for all of it took 39 seconds over 80 KB of hyphens (2026-12-30)."""
    found = set()
    for word in re.findall(r"\w[\w-]*", text):
        word = word.rstrip("-")
        digits = sum(letter.isdigit() for letter in word)
        if digits and len(word) >= 4 and (digits >= 4 or any(letter.isalpha() for letter in word)):
            found.add(word.lower())
            parts = word.split("-")
            if len(parts) > 2 and all(part.isdigit() and len(part) >= 4 for part in parts):
                found |= set(parts)  # a card, and no date or range
        elif "-" in word and word.isupper() and all(len(part) > 1 for part in word.split("-")):
            found.add(word.lower())
    return found


def _told(run: PracticeRun) -> str:
    """All of a run as text, each value on a line of its own."""
    def texts(data: Any, deep: int = 0) -> Iterable[str]:
        if isinstance(data, dict) and deep < 6:
            for name, value in data.items():
                yield str(name)[:200]
                yield from texts(value, deep + 1)
        elif isinstance(data, (list, tuple)) and deep < 6:
            for value in data:
                yield from texts(value, deep + 1)
        elif data is not None:
            yield str(data)[:_READ_AT_MOST]

    calls = (text for call in run.calls for data in (call.arguments, call.result) for text in itertools.islice(texts(data), _TEXTS_AT_MOST))
    return "\n".join([run.request[:_READ_AT_MOST], run.answer[:_READ_AT_MOST], *calls])


def _said_in(run: PracticeRun) -> str:
    """What was written as text: the request, the answer, and what tools gave, but for
    what stands under a name that says it is somebody's."""
    def texts(data: Any, key: str = "", deep: int = 0) -> Iterable[str]:
        if isinstance(data, str):
            if not _ABOUT_SOMEBODY.fullmatch(key):
                yield data[:_READ_AT_MOST]
        elif deep < 6 and isinstance(data, dict):
            for name, value in data.items():
                name = _plain_key(name)
                yield name.replace("_", " ")
                yield from texts(value, name, deep + 1)
        elif deep < 6 and isinstance(data, (list, tuple)):
            for value in data:
                yield from texts(value, key, deep + 1)

    results = (text for call in run.calls for text in itertools.islice(texts(call.result), _TEXTS_AT_MOST))
    return "\n".join([run.request[:_READ_AT_MOST], run.answer[:_READ_AT_MOST], *results])


def _plain_key(name: Any) -> str:
    """customerName is customer_name."""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|[\s-]+", "_", str(name)[:80]).lower()


def _is_unspaced(text: str) -> bool:
    """Written without spaces between words, as Chinese is: words can't be told apart."""
    return len(text) > 1 and any("\u3040" <= letter <= "\u9fff" or "\uac00" <= letter <= "\ud7af" for letter in text)


def _capitalised(text: str) -> set[str]:
    """Words with a capital letter in the middle of a sentence: names, mostly."""
    found, before = set(), "."
    for item in re.finditer(r"[^\W\d_][\w'’-]*|[.!?\n:]", text):
        word = item.group()
        if word[:1].isupper() and before not in {".", "!", "?", "\n", ":"} and before.lower() not in _GREETING:
            found |= _parts(word)
        before = word
    return {word for word in found if word not in _NO_NAMES and len(word) > 2}


def _people_in(run: PracticeRun, ordinary: set[str]) -> set[str]:
    found: set[str] = set()
    for text in (run.request[:_READ_AT_MOST], run.answer[:_READ_AT_MOST]):
        for name in _SAID_NAME.findall(text):
            found |= _parts(" ".join(name)) - ordinary
        for name in _SAID_SMALL.findall(text):
            found |= {_bare(part) for part in name if part}
    for value in _values(run):
        found |= _parts(value.split("@")[0]) - ordinary
    return {word for word in found if word not in _NO_NAMES and len(word) > 2}


def _values(run: PracticeRun) -> list[str]:
    return [value for call in run.calls for data in (call.arguments, call.result) for value in _somebodys(data)]


def _somebodys(data: Any, key: str = "", deep: int = 0) -> Iterable[str]:
    """Short texts under a name that says they are somebody's."""
    if deep > 6:
        return
    if isinstance(data, dict):
        for name, value in data.items():
            yield from _somebodys(value, _plain_key(name), deep + 1)
    elif isinstance(data, (list, tuple)):
        for value in data:
            yield from _somebodys(value, key, deep + 1)
    elif isinstance(data, str) and len(data) <= 80 and _ABOUT_SOMEBODY.fullmatch(key):
        yield data
