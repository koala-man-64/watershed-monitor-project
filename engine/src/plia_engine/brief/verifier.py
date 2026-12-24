"""Check every figure and date in a release brief against ``release_facts.json``.

A number that merely occurs somewhere in the facts proves little: with a few hundred values on file,
a made-up "0.00" for Collison would match some unrelated zero. So a text block carries one citation
per figure, in reading order, and four things must hold:

1. the cited path exists and its value equals the figure at the precision written;
2. figures and citations come in the same order, so two figures of one site cannot trade places;
3. if the path belongs to a labelled row (a site or a lake metric), that label is the last one
   named before the figure, which catches a right number written against the wrong site;
4. nothing is left over. Every digit in the text belongs to a verified figure, a verified date, a
   label or a string quoted verbatim from the facts, and numbers may not be spelled out.

What it cannot judge is wording: "rose" where the facts say it fell passes if the figures are right.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, Field

_FIGURE = re.compile(
    r"""
    (?P<date>\d{4}-\d{2}-\d{2})
    | (?P<number>(?:(?<![\w)])[-+])?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)
    """,
    re.VERBOSE,
)
_NUMBER_WORD = re.compile(
    r"\b(?:zero|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen"
    r"|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty"
    r"|ninety|hundred|thousand|million|dozen|half|third|quarter|twice|double)s?\b",
    re.IGNORECASE,
)
#: Typographic variants a writer or a language model may use for the characters matched above.
_PLAIN = str.maketrans({"\u2212": "-", "\u2010": "-", "\u2011": "-", "\u2019": "'", "\u00a0": " "})

MismatchKind = Literal[
    "missing_block",  # the brief lacks a part that has to be checked
    "uncited",  # no citation claims the figure at this point in the text
    "unknown_path",  # the citation points at nothing, or at something that is not a single value
    "wrong_value",  # the cited fact has a different value
    "wrong_subject",  # the cited fact belongs to a different site or metric than the text names
    "number_word",  # a number written out in words cannot be checked
]


class Mismatch(BaseModel):
    block: str
    kind: MismatchKind
    claim: str
    context: str = ""
    path: str | None = None
    expected: Any = None


class VerificationReport(BaseModel):
    passed: bool
    checked_claims: int
    mismatches: list[Mismatch] = Field(default_factory=list)

    def raise_for_mismatches(self) -> None:
        """Stop a publication that contains an ungrounded figure."""
        if not self.passed:
            found = "; ".join(
                f"{m.block}: {m.kind} {m.claim!r}"
                + (f" ({m.path} is {m.expected!r})" if m.path else "")
                for m in self.mismatches
            )
            raise ValueError(f"The brief is not grounded in the release facts: {found}")


class _Cited(NamedTuple):
    claim: str
    path: str
    value: Any
    subject: str | None  # label of the row the fact belongs to
    found: bool


def verify_brief_citations(
    brief: Mapping[str, Any], facts: Mapping[str, Any]
) -> VerificationReport:
    """Verify the headline, the summary, every section and the assembled markdown.

    ``brief`` follows ``generator.ReleaseBrief``. The markdown repeats the other blocks, so it may
    use any of their citations, but it is checked in full: text added only there does not slip by.
    """
    labels = _labels(facts)
    checked, mismatches = 0, []
    everything: list[Mapping[str, Any]] = []
    for name, text, citations in _blocks(brief):
        if not isinstance(text, str) or not text.strip():
            mismatches.append(Mismatch(block=name, kind="missing_block", claim=""))
            continue
        if name == "markdown":
            citations = everything
        else:
            everything += citations
        count, found = _check_block(name, text, citations, facts, labels)
        checked += count
        mismatches += found
    return VerificationReport(passed=not mismatches, checked_claims=checked, mismatches=mismatches)


def _blocks(brief: Mapping[str, Any]) -> Iterator[tuple[str, Any, Sequence[Mapping[str, Any]]]]:
    cited = brief.get("citations") or {}
    yield "headline", brief.get("headline"), cited.get("headline", [])
    yield "executive_summary", brief.get("executive_summary"), cited.get("executive_summary", [])
    for index, section in enumerate(brief.get("sections") or []):
        name = f"sections.{section.get('id', index)}"
        body = section.get("body")
        text = f"{section.get('title', '')}\n{body}" if body else None
        yield name, text, section.get("citations") or []
    yield "markdown", brief.get("markdown"), []


def _check_block(
    name: str,
    text: str,
    citations: Sequence[Mapping[str, Any]],
    facts: Mapping[str, Any],
    labels: re.Pattern[str] | None,
) -> tuple[int, list[Mismatch]]:
    text = text.translate(_PLAIN)
    cited = [_resolve(c, facts) for c in citations]
    mismatches: list[Mismatch] = []
    checked = 0

    named = [(m.start(), m.end(), m.group()) for m in labels.finditer(text)] if labels else []
    covered = [(start, end) for start, end, _ in named]
    for quote in {c.claim for c in cited if c.found and c.claim == c.value}:
        if not _FIGURE.fullmatch(quote):
            spans = [m.span() for m in re.finditer(re.escape(quote), text)]
            covered += spans
            checked += len(spans)

    def outside(match: re.Match[str]) -> bool:
        return not any(start <= match.start() < end for start, end in covered)

    def context(match: re.Match[str]) -> str:
        return " ".join(text[max(0, match.start() - 40) : match.end() + 20].split())

    position = 0
    for match in filter(outside, _FIGURE.finditer(text)):
        checked += 1
        figure = _plain_number(match.group())
        ahead = range(position, len(cited))
        found = next((i for i in ahead if _plain_number(cited[i].claim) == figure), None)
        citation = None if found is None else cited[found]
        if found is not None:
            position = found + 1
        subject = next((label for _, end, label in reversed(named) if end <= match.start()), None)
        kind = _judge(figure, subject, citation)
        if kind:
            mismatches.append(
                Mismatch(
                    block=name,
                    kind=kind,
                    claim=match.group(),
                    context=context(match),
                    path=citation.path if citation else None,
                    expected=citation.value if citation else None,
                )
            )
    mismatches += [
        Mismatch(block=name, kind="number_word", claim=match.group(), context=context(match))
        for match in filter(outside, _NUMBER_WORD.finditer(text))
    ]
    return checked, mismatches


def _judge(figure: str, subject: str | None, citation: _Cited | None) -> MismatchKind | None:
    """What is wrong with ``figure``, or ``None`` when its citation holds up."""
    if citation is None:
        return "uncited"
    if not citation.found:
        return "unknown_path"
    if not _equal(figure, citation.value):
        return "wrong_value"
    if citation.subject is not None and citation.subject != subject:
        return "wrong_subject"
    return None


def _equal(figure: str, value: Any) -> bool:
    """Whether ``figure`` is ``value`` rounded to the decimals it shows."""
    if isinstance(value, str):
        return figure == value  # dates
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        shown = Decimal(figure)
        actual = Decimal(repr(value))
    except InvalidOperation:  # a date set against a number
        return False
    half_unit = Decimal(5).scaleb(shown.as_tuple().exponent - 1)
    return abs(actual - shown) <= half_unit


def _plain_number(figure: str) -> str:
    return figure.translate(_PLAIN).replace(",", "").removeprefix("+")


def _resolve(citation: Mapping[str, Any], facts: Mapping[str, Any]) -> _Cited:
    """Follow a dotted path, remembering the label of the innermost row on the way."""
    claim, path = str(citation.get("claim", "")), str(citation.get("path", ""))
    node: Any = facts
    subject = None
    try:
        for part in path.split("."):
            node = node[int(part)] if isinstance(node, list) else node[part]
            if isinstance(node, Mapping):
                subject = node.get("label", subject)
    except (KeyError, IndexError, ValueError, TypeError):
        return _Cited(claim, path, None, None, False)
    if node is None or isinstance(node, Mapping | list):
        return _Cited(claim, path, None, None, False)
    claim = claim.translate(_PLAIN)
    value = node.translate(_PLAIN) if isinstance(node, str) else node
    return _Cited(claim, path, value, None if path.endswith(".label") else subject, True)


def _labels(facts: Mapping[str, Any]) -> re.Pattern[str] | None:
    """Matches any row label in the facts, longest first so that "M 665" is not read as 665."""
    found: set[str] = set()

    def collect(node: Any) -> None:
        if isinstance(node, Mapping):
            if isinstance(node.get("label"), str):
                found.add(node["label"])
            for child in node.values():
                collect(child)
        elif isinstance(node, list):
            for child in node:
                collect(child)

    collect(facts)
    if not found:
        return None
    names = "|".join(re.escape(label) for label in sorted(found, key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{names})(?!\w)")
