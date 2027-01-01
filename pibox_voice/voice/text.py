"""Turn a streamed LLM answer into short sentences that are safe to read aloud."""
from __future__ import annotations

import re

_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_URL = re.compile(r"(?:https?://|www\.)\S+", re.I)
_LINE_PREFIX = re.compile(r"^\s*(?:#{1,6}\s+|>\s?|[-*+•]\s+)", re.M)
_TABLE_RULE = re.compile(r"^\s*\|?[\s:|-]*-{3,}[\s:|-]*$", re.M)
_FENCE = re.compile(r"^\s*```.*$", re.M)
_EMPHASIS = re.compile(r"\*{1,3}|`+|~~|(?<!\w)_{1,3}|_{1,3}(?!\w)")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u200d\ufe0f]")

_END = re.compile(r"[.!?…]+[»”\")]*(?=\s)|[。！？]+|\n+")
# A dot after these does not end a sentence.
_ABBREVIATION = re.compile(
    r"(?:^|[\s(«.])(?:т|е|д|п|к|г|гг|в|вв|н|э|ул|пр|просп|им|см|ср|руб|коп|тыс|млн|млрд|стр|рис|др|проч|напр|св|обл|р"
    r"|mr|mrs|ms|dr|prof|vs"
    r"|[А-ЯЁA-Z])\.$", re.I)

# The whole phrase has to consist of these: "стоп" stops the assistant, "стоп музыка" is a request for the agent.
_TALKING = "говорить|болтать|рассказывать|читать|отвечать"
_STOP = (rf"стоп|стой|остановись|остановитесь|замолчи|замолчите|помолчи|хватит(?: {_TALKING})?"
         rf"|(?:прекрати|перестань|прекратите|перестаньте)(?: {_TALKING})?"
         r"|stop(?: it| talking| speaking| reading)?|shut up|be quiet")
_FILLER = "ну|все|пожалуйста|спасибо|эй|джарвис|please|thanks|thank you|ok|okay|hey|jarvis"
_STOP_PHRASE = re.compile(rf"(?:(?:{_FILLER}) )*(?:{_STOP})(?: (?:{_STOP}|{_FILLER}))*")

MIN_CHARS = 12
MAX_CHARS = 280


def clean(text: str) -> str:
    """Drop markdown, URLs and emoji; collapse whitespace."""
    text = _FENCE.sub(" ", text)
    text = _TABLE_RULE.sub(" ", text)
    text = _LINK.sub(r"\1", text)
    text = _URL.sub(" ", text)
    text = _LINE_PREFIX.sub("", text)
    text = _EMPHASIS.sub("", text)
    text = _EMOJI.sub("", text)
    text = re.sub(r"\s*\|\s*", ", ", text).strip(" ,")
    text = re.sub(r"\(\s*\)", "", text)
    text = re.sub(r"\s+", " ", text)
    return re.sub(r"\s+([.,!?…:;])", r"\1", text).strip()


def speakable(text: str) -> bool:
    return any(char.isalnum() for char in text)


def is_stop(text: str) -> bool:
    """The user asks the assistant itself to stop, and nothing else."""
    return bool(_STOP_PHRASE.fullmatch(" ".join(re.findall(r"\w+", text.casefold().replace("ё", "е")))))


def cut_notice(answer: str) -> str:
    """Said instead of the unread rest, so it has to match the language of the answer."""
    if re.search("[а-яё]", answer, re.I):
        return "Остальное не читаю: ответ слишком длинный."
    return "I'll stop here: the answer is too long."


class SentenceSplitter:
    """Feed text deltas, get complete cleaned sentences as soon as they are ready."""

    def __init__(self) -> None:
        self._buffer = ""

    def feed(self, delta: str) -> list[str]:
        self._buffer += delta
        result, start, search = [], 0, 0
        while match := _END.search(self._buffer, search):
            search = match.end()
            candidate = self._buffer[start:search]
            if match.group() == "." and _ABBREVIATION.search(candidate):
                continue
            if len(candidate.strip()) < MIN_CHARS and "\n" not in match.group():
                continue  # glue "Да." to the next sentence
            result.append(candidate)
            start = search
        self._buffer = self._buffer[start:]
        while len(self._buffer) > MAX_CHARS:
            head = self._buffer[:MAX_CHARS]
            cut = max(head.rfind(mark) for mark in (", ", "; ", ": ", " — ", " – "))
            if cut < MAX_CHARS // 3:
                cut = head.rfind(" ")
            cut = cut + 1 if cut > 0 else MAX_CHARS
            result.append(self._buffer[:cut])
            self._buffer = self._buffer[cut:]
        return [text for text in map(clean, result) if speakable(text)]

    def flush(self) -> list[str]:
        text, self._buffer = clean(self._buffer), ""
        return [text] if speakable(text) else []
