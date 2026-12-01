"""Read the "answer" string out of a JSON reply while it is still being written.

A normal JSON parser needs the whole document, but streaming wants each word as it
comes. The reply looks like this, growing from left to right:

    {"answerable": true, "citations": [...], "answer": "Yes, for up to 24 ho
                                                        ^ value starts here

Everything left of the value (the "prefix") is complete by then, so it can be parsed and
its citations checked before one word of the answer is passed on.
"""

import json
import re

_ANSWER_KEY = re.compile(r'[{,]\s*"answer"\s*:\s*"')
_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


class AnswerExtractor:
    def __init__(self) -> None:
        self._buffer = ""
        self._position = 0  # next character of the value to decode
        self._started = False
        self._ended = False

    @property
    def text(self) -> str:
        """Everything received so far, as raw JSON."""
        return self._buffer

    @property
    def started(self) -> bool:
        return self._started

    def feed(self, piece: str) -> str:
        """Add a piece of the reply; returns the new answer text in it, unescaped."""
        self._buffer += piece
        if not self._started:
            # Search the whole buffer: the key can be split across pieces. Replies are
            # small, so rescanning costs nothing noticeable.
            match = self._find_key()
            if match is None:
                return ""
            self._started = True
            self._position = match
        return self._decode()

    def prefix(self) -> dict[str, object] | None:
        """The fields before the answer, or None if it has not started yet or they do
        not parse."""
        if not self._started:
            return None
        match = self._find_key()
        assert match is not None
        try:
            # Close the empty answer string and the object to make it complete JSON.
            parsed = json.loads(self._buffer[self._buffer.index("{") : match] + '"}')
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _find_key(self) -> int | None:
        """Where the value of the top-level "answer" key starts.

        A quote could contain the text `, "answer": "` only with its quotation marks
        escaped (\\"), which the pattern does not match. A nested object with that key
        is ruled out by the parse in prefix().
        """
        match = _ANSWER_KEY.search(self._buffer)
        return match.end() if match else None

    def _decode(self) -> str:
        out: list[str] = []
        while not self._ended and self._position < len(self._buffer):
            char = self._buffer[self._position]
            if char == '"':
                self._ended = True
            elif char != "\\":
                out.append(char)
                self._position += 1
            else:
                decoded = self._escape()
                if decoded is None:
                    break  # the escape is still incomplete; wait for the next piece
                out.append(decoded)
        return "".join(out)

    def _escape(self) -> str | None:
        """Decode the escape at the position and move past it."""
        rest = self._buffer[self._position :]
        if len(rest) < 2:
            return None
        if rest[1] != "u":
            self._position += 2
            return _ESCAPES.get(rest[1], rest[1])
        if len(rest) < 6:
            return None
        length = 6
        # Emoji and other characters beyond 16 bits are written as two \\u escapes.
        if rest[2:4].lower() in {"d8", "d9", "da", "db"}:
            if len(rest) < 12 and rest[6:8] in {"", "\\", "\\u"}:
                return None
            if rest[6:8] == "\\u":
                length = 12
        try:
            decoded = json.loads(f'"{rest[:length]}"')
            # A lone half of a pair cannot be sent as UTF-8.
            decoded.encode()
        except ValueError:
            decoded = "\N{REPLACEMENT CHARACTER}"
        self._position += length
        return decoded
