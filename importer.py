from __future__ import annotations

import csv
import json
import math
import re
import urllib.parse
import urllib.request
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from typing import List, Optional, Tuple
from urllib.error import HTTPError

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
    except (OSError, HTTPException, LookupError, ValueError) as exc:
        raise RecipeImportError(f"Failed to fetch {url}: {exc}") from exc


def _read_source_text(source: str) -> Tuple[str, str]:
    if _looks_like_url(source):
        return _download_text(source), source

    path = Path(source)
    try:
        return path.read_text(encoding="utf-8"), str(path)
    except (OSError, ValueError) as exc:
        raise RecipeImportError(f"Failed to read {path}: {exc}") from exc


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
    glazy = _glazy_recipe_url(source)
    if glazy is not None:
        url, recipe_id = glazy
        return _import_glazy_recipe(url, source, recipe_id)
    text, label = _read_source_text(source)
    return _parse_recipe_text(text, label)


def _glazy_recipe_url(source: str) -> Optional[Tuple[str, str]]:
    try:
        url = urllib.parse.urlsplit(source)
    except ValueError:
        return None
    if url.scheme not in {"http", "https"}:
        return None
    if url.hostname in {"glazy.org", "www.glazy.org"}:
        match = re.fullmatch(r"/recipes/([0-9]+)/?", url.path)
        if match:
            return _glazy_page_url(match[1]), match[1]
    elif url.hostname == "api.glazy.org":
        match = re.fullmatch(r"/api/recipes/([0-9]+)/?", url.path)
        if match:
            return source, match[1]
    return None


def _glazy_page_url(recipe_id: str) -> str:
    return f"https://glazy.org/recipes/{recipe_id}"


def _import_glazy_recipe(url: str, source: str, recipe_id: str) -> Recipe:
    page_url = _glazy_page_url(recipe_id)
    if url != page_url:
        try:
            text = _download_text(url)
        except RecipeImportError as exc:
            if not isinstance(exc.__cause__, HTTPError) or exc.__cause__.code != 404:
                raise
        else:
            return _parse_glazy_recipe(text, source, recipe_id)

    text = _download_text(page_url)
    if text.lstrip().startswith("{"):
        return _parse_glazy_recipe(text, source, recipe_id)
    return _parse_glazy_html(text, source, recipe_id)


_GLAZY_METADATA_LABELS = {
    "cone": "cone",
    "firing cone": "cone",
    "cone range": "cone",
    "firing range": "cone",
    "atmosphere": "atmosphere",
    "atmospheres": "atmosphere",
    "firing atmosphere": "atmosphere",
    "surface": "surface",
    "surface type": "surface",
    "transparency": "transparency",
    "transparency type": "transparency",
    "tags": "tags",
    "description": "notes",
    "notes": "notes",
}
_GLAZY_INLINE_LABEL = re.compile(r"(?<!\w)(" + "|".join(_GLAZY_METADATA_LABELS) + r")\s*:", re.IGNORECASE)
_GLAZY_FIRING_BADGES = re.compile(
    r"(?:Cone\s+)?(?P<cone>\d{1,2}(?:\s*[-–—]\s*\d{1,2})?)?"
    r"(?:\s*(?P<atmosphere>Oxidation|Reduction|Neutral|Wood(?: Fired)?|Salt(?:/Soda)?|Soda|Raku))?"
    r"(?:\s+(?:Testing|Production|Experimental))?",
    re.IGNORECASE,
)


def _glazy_names(value: object) -> list[str]:
    if isinstance(value, list):
        return [name for item in value for name in _glazy_names(item)]
    if isinstance(value, dict):
        return _glazy_names(value.get("name"))
    if isinstance(value, str):
        return [name for part in re.split(r"[,;]", value) if (name := normalize(part))]
    return []


class _GlazyPageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.headings: dict[str, str] = {}
        self.tables: list[list[list[str]]] = []
        self.metadata: dict[str, str] = {}
        self._heading: str | None = None
        self._heading_text: list[str] = []
        self._table: list[list[str]] = []
        self._table_depth = 0
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._definition: str | None = None
        self._metadata_blocks: list[tuple[str, list[str]]] = []
        self._before_recipe = True
        self.description: list[str] = []

    def add_metadata(self, label: str, value: str) -> None:
        field = _GLAZY_METADATA_LABELS.get(normalize(label).casefold().rstrip(":"))
        if field and value:
            self.metadata.setdefault(field, value)

    def _read_metadata_block(self, tag: str, parts: list[str]) -> None:
        value = normalize("".join(parts))
        if tag == "dt":
            self._definition = value
        elif tag == "dd":
            if self._definition:
                self.add_metadata(self._definition, value)
        elif value:
            spaced = normalize(" ".join(parts))
            labels = list(_GLAZY_INLINE_LABEL.finditer(spaced))
            if labels and labels[0].start() == 0:
                for index, match in enumerate(labels):
                    label = match[1]
                    if _GLAZY_METADATA_LABELS[label.casefold()] == "notes":
                        _, _, notes = value.partition(":") if index == 0 else spaced[match.start():].partition(":")
                        self.add_metadata(label, notes.strip())
                        break
                    end = labels[index + 1].start() if index + 1 < len(labels) else len(spaced)
                    self.add_metadata(label, spaced[match.end():end].strip())
            elif self._before_recipe and "h1" in self.headings:
                firing = _GLAZY_FIRING_BADGES.fullmatch(spaced)
                if firing:
                    for field, badge in firing.groupdict().items():
                        if badge:
                            self.add_metadata(field, badge)
                elif tag == "p" and {"surface", "transparency"} & self.metadata.keys():
                    self.description.append(value)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"h2", "table"} and "h1" in self.headings:
            self._before_recipe = False
        if tag in {"dl", "dt"}:
            self._definition = None
        if tag in {"dt", "dd", "p", "li", "div", "header"}:
            self._metadata_blocks.append((tag, []))
        elif tag == "br":
            self.handle_data("\n")
        if tag in {"h1", "title"} and not self.headings.get(tag):
            self._heading = tag
            self._heading_text = []
        if tag == "table":
            self._table_depth += 1
            if self._table_depth == 1:
                self._table = []
        elif self._table_depth == 1:
            if tag == "tr":
                self._row = []
            elif tag in {"td", "th"} and self._row is not None:
                self._cell = []

    def handle_data(self, data: str) -> None:
        if self._metadata_blocks:
            self._metadata_blocks[-1][1].append(data)
        if self._heading is not None:
            self._heading_text.append(data)
        if self._table_depth == 1 and self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "dl":
            self._definition = None
        if self._metadata_blocks and tag == self._metadata_blocks[-1][0]:
            _, parts = self._metadata_blocks.pop()
            self._read_metadata_block(tag, parts)
            if self._metadata_blocks:
                parent, parent_parts = self._metadata_blocks[-1]
                parent_parts.append(" ")
                if parent in {"dt", "dd"}:
                    parent_parts.extend(parts)
                    parent_parts.append(" ")
        if tag == self._heading:
            self.headings[tag] = normalize("".join(self._heading_text))
            self._heading = None
        if tag == "table" and self._table_depth:
            if self._table_depth == 1:
                self.tables.append(self._table)
                self._row = self._cell = None
            self._table_depth -= 1
        elif self._table_depth == 1:
            if tag in {"td", "th"} and self._cell is not None and self._row is not None:
                self._row.append(normalize("".join(self._cell)))
                self._cell = None
            elif tag == "tr" and self._row is not None:
                self._table.append(self._row)
                self._row = self._cell = None


def _parse_glazy_html(text: str, source: str, recipe_id: str) -> Recipe:
    parser = _GlazyPageParser()
    try:
        parser.feed(text)
        parser.close()
    except (AssertionError, ValueError) as exc:
        raise RecipeImportError(f"Invalid Glazy recipe page from {source}: {exc}") from exc

    for table in parser.tables:
        for index, row in enumerate(table):
            columns = [cell.casefold() for cell in row]
            if "material" in columns and "amount" in columns:
                material_column, amount_column = columns.index("material"), columns.index("amount")
                break
        else:
            continue
        break
    else:
        raise RecipeImportError(f"No recipe table found in Glazy page from {source}")

    lines: list[SourceRecipeLine] = []
    role = "base"
    for row in table[index + 1:]:
        if not any(row):
            continue
        material = row[material_column] if material_column < len(row) else ""
        label = material.casefold()
        if label == "total base":
            role = "addition"
            continue
        if label == "total" or label.startswith("total "):
            break
        if not material:
            raise RecipeImportError(f"Missing material name for Glazy ingredient {len(lines) + 1} from {source}")
        amount = _glazy_amount(row[amount_column] if amount_column < len(row) else "", material)
        lines.append(SourceRecipeLine(material, amount, role, "glazy", len(lines)))

    if not lines:
        raise RecipeImportError(f"No recipe ingredients found in Glazy page from {source}")
    title = parser.headings.get("title", "").removesuffix(" | Glazy")
    for metadata_table in parser.tables:
        if metadata_table is not table:
            for row in metadata_table:
                if len(row) == 2:
                    parser.add_metadata(*row)
    metadata = parser.metadata
    return Recipe(
        parser.headings.get("h1") or title or f"Glazy Recipe {recipe_id}", "glazy", source, lines,
        cone=metadata.get("cone"),
        atmosphere=metadata.get("atmosphere"),
        surface=metadata.get("surface"),
        transparency=metadata.get("transparency"),
        tags=_glazy_names(metadata.get("tags")),
        notes=metadata.get("notes") or "\n\n".join(parser.description) or None,
    )


def _glazy_amount(text: str, material: str) -> float:
    amount = _ingredient_amount(text, material)
    if amount <= 0:
        raise RecipeImportError(f"Invalid ingredient amount for {material}: {text}")
    return amount


def _glazy_field(data: dict, *names: str):
    return next((data[name] for name in names if name in data), None)


def _glazy_text(value: object) -> str | None:
    if isinstance(value, str):
        return normalize(value) or None
    return None


def _glazy_cone(value: object) -> str | None:
    if type(value) is int:
        return str(value)
    return _glazy_text(value)


def _parse_glazy_recipe(text: str, source: str, recipe_id: str) -> Recipe:
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise RecipeImportError(f"Invalid Glazy JSON from {source}: {exc}") from exc

    if not isinstance(payload, dict):
        raise RecipeImportError(f"Invalid Glazy recipe response from {source}")
    data = payload.get("data", payload)
    for envelope in (payload, data):
        if not isinstance(envelope, dict):
            raise RecipeImportError(f"Invalid Glazy recipe response from {source}")
        api_error = envelope.get("error") or envelope.get("message")
        if api_error:
            message = api_error.get("message") if isinstance(api_error, dict) else api_error
            raise RecipeImportError(f"Glazy returned an error for {source}: {message or 'Unknown error'}")

    components = _glazy_field(data, "materialComponents", "material_components", "recipeComponents", "components")
    if not isinstance(components, list) or not components:
        raise RecipeImportError(f"No recipe ingredients found in Glazy response from {source}")

    lines = []
    for index, component in enumerate(components):
        if not isinstance(component, dict):
            raise RecipeImportError(f"Invalid Glazy ingredient {index + 1} from {source}")
        material = component.get("material")
        name = material.get("name") if isinstance(material, dict) else None
        if not isinstance(name, str) or not normalize(name):
            name = _glazy_field(component, "materialName", "name")
        if not isinstance(name, str) or not (name := normalize(name)):
            raise RecipeImportError(f"Missing material name for Glazy ingredient {index + 1} from {source}")

        raw_amount = _glazy_field(component, "percentageAmount", "percentage_amount", "amount")
        amount = _glazy_amount(str(raw_amount), name)

        additional = _glazy_field(component, "isAdditional", "is_additional")
        if isinstance(additional, str):
            additional = additional.strip().lower() in {"1", "true"}
        lines.append(SourceRecipeLine(name, amount, "addition" if additional else "base", "glazy", index))

    name = data.get("name")
    first_cone = _glazy_cone(data.get("fromOrtonConeName"))
    last_cone = _glazy_cone(data.get("toOrtonConeName"))
    cone = (
        f"{first_cone}–{last_cone}" if first_cone and last_cone and first_cone != last_cone
        else first_cone or last_cone or _glazy_cone(data.get("cone"))
    )
    notes = _glazy_text(data.get("notes")) or _glazy_text(data.get("description"))
    return Recipe(
        name=(normalize(name) if isinstance(name, str) else "") or f"Glazy Recipe {recipe_id}",
        provider="glazy",
        source=source,
        lines=lines,
        cone=cone,
        atmosphere=", ".join(_glazy_names(data.get("atmospheres") or data.get("atmosphere"))) or None,
        surface=_glazy_text(data.get("surfaceTypeName")) or _glazy_text(data.get("surface")),
        transparency=_glazy_text(data.get("transparencyTypeName")) or _glazy_text(data.get("transparency")),
        tags=_glazy_names(data.get("tags")),
        notes=_glazy_text(_strip_tags(notes)) if notes else None,
    )


def _parse_recipe_text(text: str, label: str) -> Recipe:
    digitalfire = _parse_digitalfire_xml(text, label)
    if digitalfire is not None:
        return digitalfire

    legacy_csv = _parse_legacy_recipe_csv(text, label)
    if legacy_csv is not None:
        return legacy_csv

    if "doesn't work properly without JavaScript enabled" in text and "glazy" in label.lower():
        raise RecipeImportError(
            "Could not find recipe ingredients. Use a Glazy recipe URL or import a saved Glazy export."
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
