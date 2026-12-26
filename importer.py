from __future__ import annotations

import csv
import math
import re
import urllib.parse
import urllib.request
from html import unescape
from pathlib import Path
from typing import List, Optional, Tuple

from errors import RecipeImportError
from recipe import Recipe, SourceRecipeLine
from utils import normalize


USER_AGENT = "umf-solver/0.1 (+https://github.com/mwhooker/umf-solver)"
_AMOUNT = r"[+-]?\d+(?:\.\d+)?"
_GRAMS_OR_PERCENT = r"(?:%|g|grams?)"
_AMOUNT_FIRST = re.compile(rf"^(?P<amount>{_AMOUNT})\s*{_GRAMS_OR_PERCENT}?\s+(?P<material>.+)$", re.IGNORECASE)
_AMOUNT_LAST = re.compile(rf"^(?P<material>.+?)\s+(?P<amount>{_AMOUNT})\s*{_GRAMS_OR_PERCENT}?$", re.IGNORECASE)
_UNSUPPORTED_UNIT = r"(?:kg|kilograms?|mg|milligrams?|lb|lbs|pounds?|oz|ounces?)"
_AMOUNT_LIKE = r"[+-]?(?:\d|\.\d)[\d.,/]*"
_CONE_TITLE = re.compile(r"(?:^|\s)cone\s+\d+(?:\s*[/–-]\s*\d+)?$", re.IGNORECASE)


def _looks_like_url(source: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(source)
    except ValueError as exc:
        raise RecipeImportError(f"Invalid import source: {source}") from exc
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _download_text(url: str) -> str:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=30) as resp:
            charset = resp.headers.get_content_charset() or "utf-8"
            return resp.read().decode(charset, errors="replace")
    except (OSError, LookupError, ValueError) as exc:
        raise RecipeImportError(f"Failed to fetch {url}: {exc}") from exc


def _read_source_text(source: str) -> Tuple[str, str]:
    if _looks_like_url(source):
        return _download_text(source), source

    path = Path(source)
    if not path.exists():
        raise RecipeImportError(f"Import source not found: {source}")
    try:
        return path.read_text(encoding="utf-8"), str(path)
    except (OSError, ValueError) as exc:
        raise RecipeImportError(f"Cannot read import source {source}: {exc}") from exc


def _provider_for_source(label: str) -> str:
    lowered = label.lower()
    if "digitalfire" in lowered:
        return "digitalfire"
    if "glazy" in lowered:
        return "glazy"
    return "generic"


def _ingredient_amount(text: str, material: str) -> float:
    try:
        amount = float(text)
    except ValueError as exc:
        raise RecipeImportError(f"Invalid ingredient amount or unit for {material}: {text}") from exc
    if not math.isfinite(amount):
        raise RecipeImportError(f"Invalid ingredient amount for {material}: {text}")
    return amount


def _parse_legacy_recipe_csv(text: str, source: str) -> Optional[Recipe]:
    lines = text.splitlines()
    if not lines:
        return None

    reader = csv.DictReader(lines)
    if not reader.fieldnames:
        return None
    fieldnames = [normalize(name).lower() for name in reader.fieldnames]
    if "material" not in fieldnames or "parts" not in fieldnames:
        return None

    base_lines = []
    addition_lines = []
    in_additions = False
    for line in lines[1:]:
        if not line.strip():
            in_additions = True
            continue
        if in_additions:
            addition_lines.append(line)
        else:
            base_lines.append(line)

    source_lines: List[SourceRecipeLine] = []
    for role, role_lines in (("base", base_lines), ("addition", addition_lines)):
        role_reader = csv.DictReader(role_lines, fieldnames=fieldnames)
        for row in role_reader:
            material = normalize(row.get("material") or "")
            parts = normalize(row.get("parts") or "")
            if not material or not parts:
                continue
            if material.lower() == "material" or parts.lower() == "parts":
                continue
            source_lines.append(
                SourceRecipeLine(
                    original_name=material,
                    amount=_ingredient_amount(parts, material),
                    role=role,
                    provider="generic",
                    order=len(source_lines),
                )
            )

    if not source_lines:
        return None

    return Recipe(
        name=Path(source).stem,
        provider="generic",
        source=source,
        lines=source_lines,
    )


def _without_addition_marker(line: str) -> str:
    return line[1:].lstrip() if line.startswith("+") else line


def _is_cone_title(line: str) -> bool:
    return not line.startswith("+") and _CONE_TITLE.search(line) is not None and _AMOUNT_FIRST.fullmatch(line) is None


def _parse_name(text: str) -> Optional[str]:
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _is_cone_title(line):
            return normalize(line)
        ingredient = _without_addition_marker(line)
        if _AMOUNT_FIRST.fullmatch(ingredient) or _AMOUNT_LAST.fullmatch(ingredient):
            continue
        if line.startswith("# "):
            return normalize(line[2:])
        if line.lower() not in {"added", "additions", "ingredient", "ingredients", "material amount"}:
            return normalize(line)
    return None


def _strip_tags(text: str) -> str:
    text = re.sub(r"<script\b.*?</script>", "", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<style\b.*?</style>", "", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", "\n", text)
    return unescape(text)


def _parse_digitalfire_xml(text: str, source: str) -> Optional[Recipe]:
    if "<recipeline " not in text:
        return None

    recipe_match = re.search(r'<recipe name="([^"]+)"', text)
    lines = re.findall(r'<recipeline material="([^"]+)" amount="([^"]+)"\s*/>', text)
    if not lines:
        return None

    source_lines = [
        SourceRecipeLine(
            original_name=normalize(unescape(material)),
            amount=_ingredient_amount(amount, material),
            role="base",
            provider="digitalfire",
            order=index,
        )
        for index, (material, amount) in enumerate(lines)
    ]
    return Recipe(
        name=unescape(recipe_match.group(1)) if recipe_match else None,
        provider="digitalfire",
        source=source,
        lines=source_lines,
    )


def _parse_plain_text_lines(text: str, provider: str) -> List[SourceRecipeLine]:
    lines: List[SourceRecipeLine] = []
    role = "base"

    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = normalize(raw_line)
        if not line or line.startswith("# "):
            continue
        lower = line.lower()
        if lower in {"material amount", "ingredient amount", "ingredients", "ingredient"}:
            continue
        if lower in {"added", "additions", "additional ingredients"}:
            role = "addition"
            continue
        if lower.startswith("total"):
            continue

        ingredient = _without_addition_marker(line)
        if re.match(rf"^{_AMOUNT}\s*{_UNSUPPORTED_UNIT}\s+", ingredient, flags=re.IGNORECASE):
            raise RecipeImportError(f"Unsupported ingredient unit on line {line_number}: {line}")
        if _is_cone_title(line):
            continue
        amount_match = _AMOUNT_FIRST.fullmatch(ingredient) or _AMOUNT_LAST.fullmatch(ingredient)
        if amount_match is None:
            if (
                line.startswith("+")
                or re.match(rf"^{_AMOUNT_LIKE}(?:[a-z%]+)?\s+\S", ingredient, flags=re.IGNORECASE)
                or re.search(
                    rf"\s{_AMOUNT_LIKE}(?:[a-z%]+|\s*(?:{_GRAMS_OR_PERCENT}|{_UNSUPPORTED_UNIT}))?$",
                    ingredient,
                    flags=re.IGNORECASE,
                )
            ):
                raise RecipeImportError(f"Invalid ingredient amount or unit on line {line_number}: {line}")
            continue

        amount = float(amount_match.group("amount"))
        if not math.isfinite(amount):
            raise RecipeImportError(f"Invalid ingredient amount on line {line_number}: {line}")
        material = normalize(amount_match.group("material"))

        if material.lower() in {"amount", "percent"} or amount <= 0:
            continue

        lines.append(
            SourceRecipeLine(
                original_name=material,
                amount=amount,
                role="addition" if line.startswith("+") else role,
                provider=provider,
                order=len(lines),
            )
        )

    return lines


def import_recipe(source: str) -> Recipe:
    text, label = _read_source_text(source)
    return _parse_recipe_text(text, label)


def _parse_recipe_text(text: str, label: str) -> Recipe:
    digitalfire = _parse_digitalfire_xml(text, label)
    if digitalfire is not None:
        return digitalfire

    legacy_csv = _parse_legacy_recipe_csv(text, label)
    if legacy_csv is not None:
        return legacy_csv

    if "doesn't work properly without JavaScript enabled" in text and "glazy" in label.lower():
        raise RecipeImportError(
            "Direct Glazy recipe URLs are JavaScript-driven. Export the recipe from Glazy "
            "or save/copy the ingredient text to a local file and import that file instead."
        )

    provider = _provider_for_source(label)
    plain_text = _strip_tags(text) if "<" in text and ">" in text else text
    lines = _parse_plain_text_lines(plain_text, provider)
    if not lines:
        raise RecipeImportError(f"Could not find recipe ingredients in {label}")

    return Recipe(
        name=_parse_name(plain_text) or Path(label).stem,
        provider=provider,
        source=label,
        lines=lines,
    )
