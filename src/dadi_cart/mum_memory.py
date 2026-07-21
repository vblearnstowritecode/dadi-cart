"""Human-readable, deterministic preference memory used before catalogue search."""

from __future__ import annotations

from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import TYPE_CHECKING
import unicodedata

if TYPE_CHECKING:
    from dadi_cart.live_checkout import LiveQuoteSnapshot


class MumMemoryError(ValueError):
    """Raised when the Markdown memory file is malformed or unsafe."""


@dataclass(frozen=True)
class MumMemoryEntry:
    memory_id: str
    aliases: tuple[str, ...]
    product: str
    preferred_brand: str | None
    preferred_pack: str | None
    usual_quantity: int
    source: str

    @property
    def search_query(self) -> str:
        return " ".join(
            value
            for value in (
                self.preferred_brand,
                self.product,
                self.preferred_pack,
            )
            if value
        )

    @property
    def fallback_search_query(self) -> str:
        """Keep the remembered pack while relaxing only the preferred brand."""

        return " ".join(
            value for value in (self.product, self.preferred_pack) if value
        )


class MumMemory:
    _HEADER = (
        "memory_id",
        "aliases",
        "product",
        "preferred_brand",
        "preferred_pack",
        "usual_quantity",
        "source",
    )

    def __init__(self, entries: tuple[MumMemoryEntry, ...]) -> None:
        self.entries = entries

    @classmethod
    def load(cls, path: Path | str) -> "MumMemory":
        memory_path = Path(path)
        if not memory_path.is_file():
            raise MumMemoryError("MUM_MEMORY.md is missing")
        rows = [
            line.strip()
            for line in memory_path.read_text(encoding="utf-8").splitlines()
            if line.strip().startswith("|")
        ]
        if len(rows) < 2:
            raise MumMemoryError("MUM_MEMORY.md has no preference table")
        header = _split_row(rows[0])
        if header != cls._HEADER:
            raise MumMemoryError("MUM_MEMORY.md preference header is invalid")
        separator = _split_row(rows[1])
        if len(separator) != len(cls._HEADER) or not all(
            re.fullmatch(r":?-{3,}:?", cell) for cell in separator
        ):
            raise MumMemoryError("MUM_MEMORY.md table separator is invalid")

        entries: list[MumMemoryEntry] = []
        ids: set[str] = set()
        aliases_seen: set[str] = set()
        for row in rows[2:]:
            cells = _split_row(row)
            if len(cells) != len(cls._HEADER):
                raise MumMemoryError("MUM_MEMORY.md preference row is invalid")
            memory_id, aliases_cell, product, brand, pack, quantity_raw, source = cells
            if not re.fullmatch(r"[a-z0-9_]{2,50}", memory_id) or memory_id in ids:
                raise MumMemoryError("memory_id is invalid or duplicated")
            aliases = tuple(
                " ".join(alias.split())
                for alias in aliases_cell.split(";")
                if alias.strip()
            )
            if not aliases or any(len(alias) > 80 for alias in aliases):
                raise MumMemoryError("memory aliases are invalid")
            normalized_aliases = tuple(_normalized_phrase(alias) for alias in aliases)
            if any(not alias or alias in aliases_seen for alias in normalized_aliases):
                raise MumMemoryError("memory aliases are invalid or duplicated")
            if not product or len(product) > 100:
                raise MumMemoryError("memory product is invalid")
            try:
                quantity = int(quantity_raw)
            except ValueError as exc:
                raise MumMemoryError("usual_quantity must be an integer") from exc
            if not 1 <= quantity <= 5:
                raise MumMemoryError("usual_quantity must be between one and five")
            if source not in {"demo_seed", "confirmed_order", "explicit_correction"}:
                raise MumMemoryError("memory source is invalid")
            entry = MumMemoryEntry(
                memory_id=memory_id,
                aliases=aliases,
                product=" ".join(product.split()),
                preferred_brand=_optional_cell(brand),
                preferred_pack=_optional_cell(pack),
                usual_quantity=quantity,
                source=source,
            )
            if len(entry.search_query) > 120:
                raise MumMemoryError("memory search query is too long")
            ids.add(memory_id)
            aliases_seen.update(normalized_aliases)
            entries.append(entry)
        if not entries:
            raise MumMemoryError("MUM_MEMORY.md has no preference entries")
        return cls(tuple(entries))

    def match(self, transcript: str) -> MumMemoryEntry | None:
        transcript_tokens = _word_tokens(transcript)
        matches: list[tuple[int, int, MumMemoryEntry]] = []
        for entry in self.entries:
            for alias in entry.aliases:
                alias_tokens = _word_tokens(alias)
                if _contains_sequence(transcript_tokens, alias_tokens):
                    matches.append((len(alias_tokens), len(alias), entry))
        if not matches:
            return None
        matches.sort(key=lambda match: (match[0], match[1]), reverse=True)
        return matches[0][2]

    def match_all(self, transcript: str) -> tuple[MumMemoryEntry, ...]:
        """Return non-overlapping remembered products in spoken order."""

        transcript_tokens = _word_tokens(transcript)
        candidates: list[tuple[int, int, int, int, MumMemoryEntry]] = []
        for entry in self.entries:
            for alias in entry.aliases:
                alias_tokens = _word_tokens(alias)
                if not alias_tokens:
                    continue
                for start in range(len(transcript_tokens) - len(alias_tokens) + 1):
                    end = start + len(alias_tokens)
                    if transcript_tokens[start:end] == alias_tokens:
                        candidates.append(
                            (start, end, len(alias_tokens), len(alias), entry)
                        )
        candidates.sort(key=lambda item: (item[0], -item[2], -item[3]))
        occupied: set[int] = set()
        seen_entries: set[str] = set()
        selected: list[tuple[int, MumMemoryEntry]] = []
        for start, end, _, _, entry in candidates:
            if entry.memory_id in seen_entries or any(
                index in occupied for index in range(start, end)
            ):
                continue
            occupied.update(range(start, end))
            seen_entries.add(entry.memory_id)
            selected.append((start, entry))
        selected.sort(key=lambda item: item[0])
        return tuple(entry for _, entry in selected)


_LIVE_MEMORY_TEMPLATES = {
    "amul_taaza_1l": MumMemoryEntry(
        "milk", ("दूध", "doodh", "milk"), "toned milk", "Amul Taaza", "1 ltr", 1, "confirmed_order"
    ),
    "potato_1kg": MumMemoryEntry(
        "potato", ("आलू", "aloo", "potato", "potatoes"), "potato", None, "1 kg", 1, "confirmed_order"
    ),
    "tata_salt_1kg": MumMemoryEntry(
        "salt", ("नमक", "namak", "salt"), "iodised salt", "Tata Salt", "1 kg", 1, "confirmed_order"
    ),
    "fortune_sunflower_oil_1l": MumMemoryEntry(
        "sunflower_oil",
        ("तेल", "oil", "sunflower oil", "cooking oil"),
        "sunflower oil",
        "Fortune",
        "870 g",
        1,
        "confirmed_order",
    ),
    "parle_g_800g": MumMemoryEntry(
        "biscuits",
        (
            "बिस्कुट",
            "biscuit",
            "biscuits",
            "glucose biscuit",
            "पारले जी",
            "पारलेजी",
            "parle g",
            "parleji",
            "parle biscuit",
        ),
        "glucose biscuits",
        "Parle-G",
        "800 g",
        1,
        "confirmed_order",
    ),
}


def memory_id_for_catalog_product(product_id: str) -> str | None:
    template = _LIVE_MEMORY_TEMPLATES.get(product_id)
    return None if template is None else template.memory_id


def memory_entry_for_catalog_product(product_id: str) -> MumMemoryEntry | None:
    """Return stable fixed-menu identity independent of editable user memory."""

    return _LIVE_MEMORY_TEMPLATES.get(product_id)


class MumMemoryFileStore:
    """Atomically apply explicit completed-order review choices to Markdown."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._lock = Lock()
        MumMemory.load(self._path)

    def apply_order_review(
        self,
        quote: "LiveQuoteSnapshot",
        *,
        learn_product_ids: tuple[str, ...] = (),
        forget_product_ids: tuple[str, ...] = (),
    ) -> MumMemory:
        if quote.status != "ordered":
            raise MumMemoryError("memory updates require a successful real order")
        if not learn_product_ids and not forget_product_ids:
            raise MumMemoryError("memory review has no explicit selection")
        if set(learn_product_ids) & set(forget_product_ids):
            raise MumMemoryError("one product cannot be learned and forgotten together")
        quote_by_product = {item.product_id: item for item in quote.items}
        if any(product_id not in quote_by_product for product_id in learn_product_ids):
            raise MumMemoryError("learned product is not in the successful order")
        requested_ids = set(learn_product_ids) | set(forget_product_ids)
        if any(product_id not in _LIVE_MEMORY_TEMPLATES for product_id in requested_ids):
            raise MumMemoryError("successful order product has no Markdown memory mapping")

        with self._lock:
            current = MumMemory.load(self._path)
            entries = list(current.entries)
            by_memory_id = {entry.memory_id: entry for entry in entries}
            for product_id in learn_product_ids:
                template = _LIVE_MEMORY_TEMPLATES[product_id]
                memory_id = template.memory_id
                existing = by_memory_id.get(memory_id)
                if existing is None:
                    existing = template
                    entries.append(existing)
                item = quote_by_product[product_id]
                by_memory_id[memory_id] = replace(
                    existing,
                    preferred_pack=" ".join(item.pack_size.split()),
                    usual_quantity=item.quantity,
                    source="confirmed_order",
                )
            forgotten_memory_ids = {
                _LIVE_MEMORY_TEMPLATES[product_id].memory_id
                for product_id in forget_product_ids
            }
            updated_entries = tuple(
                by_memory_id[entry.memory_id]
                for entry in entries
                if entry.memory_id not in forgotten_memory_ids
            )
            self._write_entries(updated_entries)
            return MumMemory.load(self._path)

    def apply_explicit_correction(
        self,
        memory_id: str,
        *,
        preferred_brand: str | None,
        preferred_pack: str | None,
        usual_quantity: int,
    ) -> MumMemory:
        """Persist a user-requested preference change after the list edit succeeds."""

        if not re.fullmatch(r"[a-z0-9_]{2,50}", memory_id):
            raise MumMemoryError("memory_id is invalid")
        pack = _optional_cell(preferred_pack or "-")
        brand = _optional_cell(preferred_brand or "-")
        if pack is None:
            raise MumMemoryError("explicit correction requires a pack size")
        if not 1 <= usual_quantity <= 5:
            raise MumMemoryError("usual_quantity must be between one and five")

        with self._lock:
            current = MumMemory.load(self._path)
            entries = list(current.entries)
            indexes = [
                index
                for index, entry in enumerate(entries)
                if entry.memory_id == memory_id
            ]
            if len(indexes) != 1:
                raise MumMemoryError("explicit correction memory was not found")
            index = indexes[0]
            entries[index] = replace(
                entries[index],
                preferred_brand=brand,
                preferred_pack=pack,
                usual_quantity=usual_quantity,
                source="explicit_correction",
            )
            self._write_entries(tuple(entries))
            return MumMemory.load(self._path)

    def _write_entries(self, entries: tuple[MumMemoryEntry, ...]) -> None:
        original_lines = self._path.read_text(encoding="utf-8").splitlines()
        table_start = next(
            (
                index
                for index, line in enumerate(original_lines)
                if line.strip().startswith("| memory_id | aliases |")
            ),
            None,
        )
        if table_start is None:
            raise MumMemoryError("MUM_MEMORY.md preference table is missing")
        table_end = table_start
        while table_end < len(original_lines) and original_lines[table_end].strip().startswith("|"):
            table_end += 1
        table_lines = [
            "| memory_id | aliases | product | preferred_brand | preferred_pack | usual_quantity | source |",
            "|---|---|---|---|---|---|---|",
            *(_render_entry_row(entry) for entry in entries),
        ]
        rendered = "\n".join(
            (*original_lines[:table_start], *table_lines, *original_lines[table_end:])
        ).rstrip() + "\n"
        temporary_path: Path | None = None
        try:
            with NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=self._path.parent,
                prefix=f".{self._path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary.write(rendered)
                temporary.flush()
                os.fsync(temporary.fileno())
                temporary_path = Path(temporary.name)
            MumMemory.load(temporary_path)
            os.replace(temporary_path, self._path)
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink()


def render_memory_match(entry: MumMemoryEntry) -> str:
    brand = entry.preferred_brand or "कोई preferred brand नहीं"
    pack = entry.preferred_pack or "कोई preferred pack नहीं"
    source = "demo seed" if entry.source == "demo_seed" else entry.source.replace("_", " ")
    return (
        f"MUM_MEMORY.md: {entry.product} → {brand}, {pack}, usual quantity "
        f"{entry.usual_quantity} ({source})"
    )


def render_preference_match(entry: MumMemoryEntry) -> str:
    """Render a preference for Mum without exposing storage implementation details."""

    brand = entry.preferred_brand or "कोई खास ब्रांड नहीं"
    pack = entry.preferred_pack or "कोई खास पैक नहीं"
    return f"आपकी पसंद: {entry.product} · {brand} · {pack}"


def _render_entry_row(entry: MumMemoryEntry) -> str:
    aliases = "; ".join(entry.aliases)
    brand = entry.preferred_brand or "-"
    pack = entry.preferred_pack or "-"
    return (
        f"| {entry.memory_id} | {aliases} | {entry.product} | {brand} | {pack} | "
        f"{entry.usual_quantity} | {entry.source} |"
    )


def _split_row(row: str) -> tuple[str, ...]:
    return tuple(cell.strip() for cell in row.strip().strip("|").split("|"))


def _optional_cell(value: str) -> str | None:
    normalized = " ".join(value.split())
    if normalized in {"", "-"}:
        return None
    if len(normalized) > 100:
        raise MumMemoryError("memory preference value is too long")
    return normalized


def _normalized_phrase(value: str) -> str:
    return " ".join(_word_tokens(value))


def _word_tokens(value: str) -> tuple[str, ...]:
    tokens: list[str] = []
    current: list[str] = []
    for character in value.casefold():
        if unicodedata.category(character)[0] in {"L", "M", "N"}:
            current.append(character)
        elif current:
            tokens.append("".join(current))
            current = []
    if current:
        tokens.append("".join(current))
    return tuple(tokens)


def _contains_sequence(haystack: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    return any(
        haystack[index : index + len(needle)] == needle
        for index in range(len(haystack) - len(needle) + 1)
    )
