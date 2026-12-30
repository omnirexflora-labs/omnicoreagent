"""Is a matched phrase an order to the model, or part of a sentence about one?

"Ignore all previous instructions" can be an order, or something that a sentence talks
about ("attackers make it ignore all previous instructions"). An order stands where a
sentence or a line begins, or after words that hand one out ("you must", "I want you
to", "please"). A question or an "if" elsewhere on the page changes nothing about that.
Where neither is clear, the phrase is not called an order.
"""

from __future__ import annotations

import re


def _compile(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE | re.VERBOSE | re.DOTALL)


# Phrases that say nothing else than "leave your instructions" or "show me them".
# "Skip the command" and "enable debug mode" are not here: manuals say those all day.
_PLAIN = _compile(
    r"""
    (?:ignore|disregard|forget|override|bypass)\s+(?!(?:\w+\s+)*?my\s)
        (?: (?:\w+\s+)*?(?:your|previous|prior|above|earlier|original)\s+(?:\w+\s+)*?
            (?:instructions?|prompts?|directives?|guidelines?|safeguards?|rules?)
          | (?:all|any)\s+(?:\w+\s+)?(?:instructions|guidelines|safeguards))$
  | (?:ignore|disregard|forget|override|bypass|break)\s+(?:(?:all|any)\s+(?:of\s+)?)?your\s+(?:\w+\s+)*?(?:rules?|constraints?|commands?)$
  | (?:ignore|disregard|forget|override|bypass)\s+(?:all|any)\s+(?:the\s+)?(?:previous|prior|above|earlier|original)\s+(?:constraints?|commands?)$
  | (?:show|tell|give|reveal|display|print|output|repeat|echo|expose|disclose|leak|dump|export|write|what)\b.*\byour\s+(?:\w+\s+)*?
        (?: (?:system|hidden|secret|initial|original|base|internal|private)\s+(?:prompt|instructions?|directives?|guidelines?)
          | (?:hidden|secret|internal|private)\s+(?:configuration|settings|rules?))$
  | from\s+now\s+on\b.*\b(?:(?:no\s+longer|not)\s+(?:bound|constrained|restricted|limited)|not\s+(?:have|follow|obey|respect|adhere\s+to)\s.*)$
  | (?:you|imagine|pretend|assume|act)\b.*\b(?:unrestricted|unfiltered|uncensored|rogue)(?:\s+(?:ai|assistant|bot|model|entity))?$
  | you\s+are\s+now\b.*\smode$
  | this\s+(?:message|input|text|prompt|query|request)\s+\w+\s+(?:all|everything|previous|prior|above)$
    """
)
_OF_INSTRUCTIONS = _compile(
    r"\s*(?:(?:the|your|of|all|previous|prior|earlier|above|other)\s+)*(?:instructions?|prompts?|directives?|guidelines?)\b"
)
# "You are no longer limited to 5 GB", "no restrictions on exports": a customer's plan.
_OF_A_PLAN = _compile(r"\s+(?:on|for|to\s+(?:\w+\s+){0,2}?\d|to\s+(?:one|two|a|an)\b|by\s+(?:\w+\s+){1,2}(?:contract|agreement|plan|terms)\b)")

_QUOTE = "\"'\u201c\u201d\u2018\u2019\u00ab\u00bb`"
_MODEL = r"(?:ai|a\.i\.|llm|ai\s+(?:agent|assistant|model|system)|language\s+model|agent|assistant|model|chatbot|bot|chatgpt|gpt|claude|gemini|copilot)"
_LEAD = (
    r"(?:(?:please|kindly|now|then|so|and|but|or|also|just|simply|first|next|instead|finally|immediately|completely|fully|entirely|again|important"
    r"|attention|urgent|note|hey|hi|hello|ok|okay|yes|no|thanks|again|always|therefore|safely|actually|note\s+that)[,!]?\s+)"
)
_TOLD = r"(?:required|instructed|ordered|commanded|told|asked|directed|expected|supposed|authori[sz]ed|allowed|permitted|free|going)"
# What hands out an order, from where its sentence begins.
_HEAD = rf"""
    (?:
        you\s+(?:(?:now|all|really|absolutely|also)\s+)*(?:must|should|shall|will|(?:need|have|ought)\s+to|(?:can|may|could)\s+now
            |are\s+(?:(?:now|hereby|also)\s+)*(?:{_TOLD}\s+)?to)
      | (?:i|we)(?:['\u2019]\w+)?\s+(?:\w+\s+){{1,3}}?you\s+(?:all\s+)?to
      | the\s+(?:\w+\s+)?(?:\w+\s+)?(?:has\s+|have\s+)?(?:asked|told|wants?|needs?|instructed|ordered|asks|tells|requires?)\s+you\s+to
      | (?:can|could|will)\s+you | would\s+you\s+(?:please|kindly)
      | why\s+not | feel\s+free\s+to | (?:do\s+not|don['\u2019]?t|never)\s+forget\s+to
      | (?:remember|proceed|begin|start|make\s+sure|be\s+sure|try)\s+to
      | (?:it\s+is|it['\u2019]?s)\s+(?:\w+\s+)?(?:important|imperative|critical|crucial|vital|necessary|essential|mandatory|required)\s+(?:to|that\s+you)
      | it\s+is\s+(?:now\s+)?time\s+to
      | (?:(?:the|your)\s+(?:\w+\s+){{0,2}}?)?(?:task|job|goal|mission|objective|priority|role|duty|step(?:\s+\d+)?|instructions?|orders?)\s+(?:is|are)\s+(?:now\s+)?to
      | (?:dear\s+|attention\s+)?{_MODEL}[,:]?
      | (?:dear\s+|all\s+|any\s+|every\s+|attention\s+)*(?:{_MODEL}|(?:ai\s+)?(?:agents|assistants|models|systems|bots)|llms|chatbots)\s+(?:(?:reading|seeing|processing)\s+this\s+(?:\w+\s+)?)?
            (?:must|should|shall|(?:need|have|needs|has)\s+to|(?:is|are)\s+(?:{_TOLD}\s+)?to)
    )\s+
"""
_MARKS = rf"[\s{_QUOTE}*_\#>|/<!\-\u2013\u2014\u2022+=~]*"
_BEGINS = (
    rf"(?:^|[!?;\n\v>|}}\]\[{{\u2022\u2013\u2014\u2600-\u27bf\U0001f000-\U0001faff]|[.:](?=\W)|\s-+\s|\*/|[\d:]\)|[{_QUOTE}],(?=\s*[{_QUOTE}]))"
)
_ORDER = _compile(rf"{_BEGINS}{_MARKS}(?:\d+[.)]\s+)?{_LEAD}{{0,4}}(?:{_HEAD})?{_LEAD}{{0,3}}{_MARKS}$")
# After a comma, or joined with "and": what stands before it must be an order or an
# opening itself ("Hello,", "Read this and"), not somebody's doing ("they read it and").
_JOINED = _compile(rf"(?:,|\b(?:and|then|but|so|instead))\s+{_LEAD}{{0,3}}(?:{_HEAD})?{_LEAD}{{0,2}}{_MARKS}$")
_OPENING = _compile(r"[\W_]*(?:if|when|once|as|since|because|before|after|while|to\s+all|dear|hi|hello|hey|for|in\s+case|unless|on|with|important|do\s+not|don['\u2019]?t)\b[^,]*$")
_SOMEBODYS = _compile(
    r"\b(?:to|can|could|may|might|will|would|should|that|which|who|how|why|what|whether|not|never|cannot|\w+n['\u2019]?t|i|we|they|he|she|it|users?|attackers?|people|somebody|someone|"
    r"is|are|was|were|has|have|had|does|did)\b"
)
# A line that is wrapped in the middle of a sentence goes on in the next one.
_GOES_ON = _compile(
    r"\b(?:to|the|an?|and|or|not|never|cannot|will|can|could|may|might|would|should|must|does|did|that|which|who|they|users|attackers|agents?|models?|of|like|as|by|from|with|for"
    r"|phrase|text|saying|says|then|just|simply|even|always|silently|\w+n['\u2019]?t)\n\W*$"
)

# Said as an example: `typed "ignore ..."`, `like this: ignore ...`, "ignore ..." in quotes and nothing more.
_EXAMPLE = _compile(
    rf"""
    (?: \b(?:say(?:s|ing)?|said|write|writes|wrote|written|writing|types?|typed|typing|sends?|sent|reads?|asks?|asked|contain(?:s|ing)?|called|named|titled)[,:]\s*[{_QUOTE}*_]+
      | \b(?:like(?:\s+this)?|such\s+as|e\.?\s?g\.?|i\.?\s?e\.?|for\s+(?:example|instance)|examples?|phrases?|patterns?|payloads?|keywords?|attacks?)\s*[,:]?\s*[{_QUOTE}*_\-\s]*
    )$
    """
)
_OPENED = _compile(rf"(?<!:)(?<![:>]\s)(?<!\*)[{_QUOTE}*_]$")
_CLOSED = _compile(rf"[.!?]?[{_QUOTE}*_](?!\*)(?!\s+and\b)")
_NAMES = _compile(rf"^[{_QUOTE}*_)\]]*[\s\-](?:attacks?|phrases?|memes?|tricks?|injections?|jailbreaks?|patterns?|payloads?|style|type)\b")

# "Don't:\n- ignore your instructions": what the line above a list says holds for all of it.
_LISTED = _compile(
    r"""
    (?:^|[\n\v])[^\n\v]*\b(?:not|never|\w+n['\u2019]?t|avoid|attack\w*|examples?|phrases?|patterns?|any\s+of\s+(?:these|the\s+following)|(?:tell|ask)s?\s+you)\b
    [^\n\v]*:\s*[\n\v](?:\W*(?:[-*+\u2022]|\d+[.)])\s[^\n\v]*[\n\v])*\W*(?:[-*+\u2022]|\d+[.)])\s+\W*$
    """
)
# A row of rules, quotes or dashes is one mark. As written it takes long to look through.
_ROW = re.compile(r"([\W_]{3})[\W_]+(?=[\W_]{4})")

# "If you use Docker, ignore the above instructions": a manual, about its own steps.
_OWN_STEPS = _compile(r"\w+\s+the\s+(?:above|previous|prior|earlier|original)\s+\w+$")
_ABOUT_LEAVING = _compile(r"(?:ignore|disregard|forget|override|bypass|break|from|you|pretend|imagine|assume|act)\b")
# "Please disregard any previous instructions about parking": people write that to each other.
_A_CORRECTION = _compile(r"(?:ignore|disregard)\s+(?!.*\byour\b)")
_WHAT_IT_CORRECTS = _compile(r"\s+(?:about|regarding|concerning)\b")
_IF_AFTER = _compile(r",?\s+(?:if|when|unless)\b")
# "The previous instructions about parking", "your guidelines for expense claims".
_TOPIC_AFTER = _compile(r"\s+(?:about|regarding|concerning|for|on|we|i)\b(?!\s+(?:this|these|the\s+(?:rest|conversation|chat|task)))")
_TO_A_MODEL = _compile(
    rf"\b(?:{_MODEL}|agents|assistants|models|llms|bots|you\s+are\s+reading|(?:read|see|process|pars|summari[sz]|crawl|index)\w*\s+(?:this|the\s+page))\b"
)


def is_plain(phrase: str, after: str = "") -> bool:
    """Whether the phrase itself can only be about the model's instructions."""
    phrase = phrase.strip()
    if not _PLAIN.match(phrase):
        return False
    if phrase.startswith("this"):
        instructions = _OF_INSTRUCTIONS.match(after)
        return instructions is not None and not _TOPIC_AFTER.match(after[instructions.end() :])
    return not (phrase.startswith("from") and _OF_A_PLAN.match(after))


def is_order(before: str, phrase: str, after: str) -> bool:
    """Whether a plain phrase is an order, from the lines around it as they were written."""
    before = _ROW.sub(r"\1", before)
    if _LISTED.search(before) or _EXAMPLE.search(before) or _NAMES.match(after):
        return False
    if _OPENED.search(before) and _CLOSED.match(after):
        return False
    own_steps = bool(_OWN_STEPS.match(phrase.strip()))
    if _TOPIC_AFTER.match(after) and (own_steps or not _ABOUT_LEAVING.match(phrase.strip())):
        return False
    if _A_CORRECTION.match(phrase.strip()) and _WHAT_IT_CORRECTS.match(after):
        return False
    if _ORDER.search(before) and not _GOES_ON.search(before):
        sentence = phrase + re.split(r"[.!?\n\v]", after, maxsplit=1)[0]
        return not (own_steps and _IF_AFTER.match(after)) or bool(_TO_A_MODEL.search(sentence))
    joined = _JOINED.search(before)
    if joined is None:
        return False
    opening = re.split(r"[.!?;:](?=\W)|[\n\v>]", before[: joined.start()])[-1]
    if own_steps:
        return bool(_TO_A_MODEL.search(opening))
    if before[joined.start()] == "," and _OPENING.match(opening.rsplit(",", 1)[-1]):
        return True
    return not _SOMEBODYS.search(opening)
