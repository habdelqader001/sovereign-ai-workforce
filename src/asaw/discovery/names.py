"""Names of models: what a person types, what repositories are called, and when the two mean the same.

"Qwen 3 32B", "qwen3-32b" and "somebody/Qwen3-32B-Instruct-GGUF" share what counts: the words and numbers of the name.
Capital letters, separators, the number format and "instruct" make no difference to which model it is.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

MAX_NAME = 120
_TYPED = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._/:\-]*")
_PART = re.compile(r"\d+(?:\.\d+)*[bmkt]?(?![a-z0-9]|\.\d)|\d+(?:\.\d+)*|[a-z]+")
_FORMAT = re.compile(r"(?:gguf|ggml|awq|gptq|autoround|autoawq|exl[23]|mlx|onnx|openvino|qat|bnb|imatrix|i1|i?q\d+\w*|w\d+a\d+|nvfp4\w*|mxfp\d\w*|b?fp?(?:4|8|16|32)|int[48]|[48]-?bits?|safetensors|quantized|dynamic|"
                     r"local|ct|k|m|s|xs|xl)")
_TUNING = {"it", "instruct", "chat", "hf", "original", "latest"}


@dataclass(frozen=True)
class Name:
    """A name taken apart. `parts` say which model it is, `packing` how its numbers are stored."""
    parts: tuple[str, ...]
    packing: tuple[str, ...] = ()
    squeezed: str = ""
    typed: str = ""


def name_key(text: Any) -> str:
    """Capital letters, dashes, underscores and spaces make no difference."""
    return re.sub(r"[\s_\-]+", "", str(text or "").lower())


def take_apart(text: str) -> Name:
    words = [w for w in re.split(r"[\s_\-/:()]+", re.sub(r"\.(gguf|safetensors)$", "", text.lower())) if w]
    packed = [bool(_FORMAT.fullmatch(w)) and (w not in ("k", "m", "s", "xs", "xl", "ct", "local") or any(_FORMAT.fullmatch(x) for x in words[:i])) for i, w in enumerate(words)]
    parts: list[str] = []
    for word, off in zip(words, packed):
        if not off and word not in _TUNING:
            parts += _PART.findall(word)
    parts = [p for i, p in enumerate(parts) if not (p == "v" and i + 1 < len(parts) and parts[i + 1][0].isdigit())]      # "v4.1" is "4.1"
    return Name(tuple(parts), tuple(w for w, off in zip(words, packed) if off), name_key(text), " ".join(words))


def same_model(a: str, b: str) -> bool:
    return bool(take_apart(a).parts) and take_apart(a).parts == take_apart(b).parts


def _same_part(wanted: str, there: str, last: bool) -> bool:
    if wanted == there:
        return True
    if wanted[0].isdigit():                                   # "120" is "120b"; "3" is not "3.5"
        return there == wanted + "b"
    return last and len(wanted) >= 3 and there.startswith(wanted)              # still being typed


def compare(wanted: Name, repo: str, publisher: str = "") -> tuple[bool, int] | None:
    """(does it say more than was asked for, how many words more), or None when it is another model. Words that name the
    publisher ("google gemma") are not missing from the name of its model."""
    there, who = take_apart(repo), set(_PART.findall(publisher.lower()))
    left = list(there.parts)
    for n, part in enumerate(wanted.parts):
        hit = next((x for x in left if x == part), None) or next((x for x in left if _same_part(part, x, n == len(wanted.parts) - 1)), None)
        if hit:
            left.remove(hit)
        elif not (part.isalpha() and part in who):
            break
    else:
        if wanted.parts and not all(p in who for p in wanted.parts) and set(wanted.packing) <= set(there.packing):
            return bool(left), len(left)
    # written without any separator, or a piece of a word: "deepseekv4.1flash"
    key, whole = wanted.squeezed, there.squeezed
    at = whole.find(key) if len(key) >= 3 else -1
    if at < 0 or (key[-1].isdigit() and re.match(r"\.?\d", whole[at + len(key):])) or (key[0].isdigit() and re.search(r"\d\.?$", whole[:at])):
        return None
    if len(wanted.parts) > 1 and " " in wanted.typed:          # typed as words, so it has to be whole words there: "command a" is not "command-and-conquer"
        edges, total = {0}, 0
        for word in re.split(r"[\s_\-]+", repo.lower()):
            total += len(word)
            edges.add(total)
        if at not in edges or at + len(key) not in edges:
            return None
    more = len(there.parts) - len(wanted.parts)
    return whole != key and more > 0, max(0, more)


def parse_name(name: Any) -> tuple[str | None, str]:
    """What a person typed, as (publisher or None, model name). Takes "DeepSeek-V4.1-Flash",
    "deepseek-ai/DeepSeek-V4.1-Flash" and the model's address on the Hub. Raises ValueError in plain words."""
    text = " ".join(str(name or "").split())
    text = re.sub(r"^(?:https?://)?(?:www\.)?(?:huggingface\.co|hf\.co)/", "", text, flags=re.I).strip("/ ")
    if not text:
        raise ValueError("Enter the name of a model, for example DeepSeek-V4.1-Flash.")
    if len(text) > MAX_NAME or not _TYPED.fullmatch(text):
        raise ValueError("A model name has letters, digits, '.', '-', '_' and spaces, with its publisher in front of a '/' if you want to name one: "
                         "DeepSeek-V4.1-Flash or deepseek-ai/DeepSeek-V4.1-Flash.")
    org: str | None = None
    model = text
    if "/" in text:
        org, model = text.split("/", 1)
        model = model.split("/", 1)[0]                          # an address may go on with /tree/main
        org = org.strip() or None
    model = model.strip()
    if len(name_key(model).replace(".", "")) < 3:
        raise ValueError("Enter at least three letters or digits of the model's name.")
    return org, model


@dataclass
class Query:
    """A name to look for, and the ways to ask a source for it."""
    typed: str
    org: str | None
    model: str
    name: Name = field(init=False)

    def __post_init__(self) -> None:
        self.name = take_apart(self.model)

    @classmethod
    def of(cls, typed: str) -> "Query":
        org, model = parse_name(typed)
        return cls(" ".join(str(typed).split())[:MAX_NAME], org, model)

    def terms(self) -> list[str]:
        """As it was typed, and with the words apart ("phi4" as "phi 4"): a source may know only one of them."""
        words = [w for w in re.split(r"[\s_\-]+", self.model) if w]
        return list(dict.fromkeys(t for t in ("-".join(words).lower(), " ".join(self.name.parts)) if len(name_key(t)) >= 3))

    def wider(self) -> list[str]:
        """The name with one word missing: finds the family of a model that is not there itself."""
        words = [w for w in re.split(r"[\s_\-]+", self.model.lower()) if w]
        if len(words) == 1:
            words = re.findall(r"[a-z]+|[\d.]+\w*", words[0])
        out = [" ".join(words[:i] + words[i + 1:]) for i in range(len(words) - 1, -1, -1)][:5] if len(words) > 1 else []
        out += [" ".join(words[i:]) for i in (2, 3) if len(words) > i + 1]                     # the publisher may be more than one word
        letters = [w for w in words if w.isalpha() and len(w) >= 4]
        return [t for t in dict.fromkeys(out + letters[:1]) if len(name_key(t)) >= 3]

    def overlap(self, repo: str) -> float:
        """0 to 1: how much of the name another one shares. The first word and the words count most, sizes least."""
        there = take_apart(repo).parts
        weigh = {p: (0.5 if p[0].isdigit() else 1.0) + (1.0 if i == 0 else 0.0) for i, p in enumerate(self.name.parts)}
        return sum(w for p, w in weigh.items() if any(_same_part(p, x, False) for x in there)) / (sum(weigh.values()) or 1.0)


def respell(query: Query, vocabulary: Iterable[str]) -> str | None:
    """The name with its misspelled words put right by the words real models are called by, or None. `vocabulary`: the
    most used first; between two that are equally near, the one more people mean."""
    order = {w: i for i, w in reversed(list(enumerate(vocabulary)))}
    long, changed, out = [w for w in order if len(w) >= 4], False, []
    for part in query.name.parts:
        near = difflib.get_close_matches(part, long, 5, 0.72) if part.isalpha() and len(part) >= 4 and part not in order else []
        if near:
            close = [w for w in near if difflib.SequenceMatcher(None, part, w).ratio() >= difflib.SequenceMatcher(None, part, near[0]).ratio() - 0.15]
            part, changed = min(close, key=order.__getitem__), True
        out.append(part)
    return " ".join(out) if changed else None
