"""Form editor for the draft ballot (T276).

The editor posts its fields in document order: for each position one `pos_title` and `pos_count`
(how many candidates it holds), and for each candidate, across all positions in order, one
`cand_label`, `cand_image_path` and `cand_image_sha256`. A position that is shown on the same
screen as the position above it also posts `pos_join` with its own 1-based place in the list (T287:
this replaces the typed screen number). This module turns the fields into the same list of
positions that the raw ballot text holds, and that goes through the same checks and the same
database function. The server stays the judge: the browser script only moves fields around.

Screens are always runs of adjacent positions here: a screen starts at a position that does not
join the one above, and joined positions follow it. The stored `group` field keeps its meaning
(positions sharing a number appear together on one voter screen); the numbers are assigned here
from the screen order, and a screen of one position gets no group, as before.
"""

from __future__ import annotations

from typing import Optional, Tuple

MAX_POSITIONS = 60
MAX_CANDIDATES_TOTAL = 400
MAX_TEXT = 200


def _clean(value: str) -> str:
    return " ".join((value or "").split())


def _joined_places(form):
    """Set of 1-based places whose switch is on, or None if any value is not a whole number."""
    places = set()
    for raw in form.getlist("pos_join"):
        raw = (raw or "").strip()
        if not raw.isascii() or not raw.isdigit():
            return None
        places.add(int(raw))
    return places


def form_to_editor(form) -> list:
    """Best-effort rebuild of the editor from posted fields, so a refused save keeps what was typed."""
    titles = form.getlist("pos_title")
    counts = form.getlist("pos_count")
    labels = form.getlist("cand_label")
    paths = form.getlist("cand_image_path")
    digests = form.getlist("cand_image_sha256")
    joined = _joined_places(form) or set()
    rows, cursor = [], 0
    for index, title in enumerate(titles[:MAX_POSITIONS]):
        try:
            size = max(0, int(counts[index]))
        except (IndexError, ValueError):
            size = 0
        choices = []
        for at in range(cursor, min(cursor + size, len(labels))):
            choices.append({
                "label": labels[at][:MAX_TEXT],
                "image_path": (paths[at] if at < len(paths) else "") or None,
                "image_sha256": (digests[at] if at < len(digests) else "") or None,
            })
        cursor += size
        rows.append({
            "title": title[:MAX_TEXT],
            "joined": index > 0 and (index + 1) in joined,
            "choices": choices,
        })
    return rows


def form_to_ballot(form) -> Tuple[Optional[list], Optional[str]]:
    """Return (positions, None) or (None, plain-language problem)."""
    titles = form.getlist("pos_title")
    counts = form.getlist("pos_count")
    labels = form.getlist("cand_label")
    paths = form.getlist("cand_image_path")
    digests = form.getlist("cand_image_sha256")

    if not titles:
        return None, "Add at least one position."
    if len(titles) > MAX_POSITIONS or len(labels) > MAX_CANDIDATES_TOTAL:
        return None, "That is more positions or candidates than this page accepts."
    if len(titles) != len(counts) or not (len(labels) == len(paths) == len(digests)):
        return None, "The form was incomplete. Reload the page and try again."
    joined = _joined_places(form)
    if joined is None or any(place < 1 or place > len(titles) for place in joined):
        return None, "The form was incomplete. Reload the page and try again."
    if 1 in joined:
        return None, "The first position has none above it to join. Switch that off."
    try:
        sizes = [int(c) for c in counts]
    except ValueError:
        return None, "The form was incomplete. Reload the page and try again."
    if any(n < 0 for n in sizes) or sum(sizes) != len(labels):
        return None, "The form was incomplete. Reload the page and try again."

    positions = []
    screen_of = []
    cursor = 0
    for index, title in enumerate(titles):
        title = _clean(title)
        if not title:
            return None, f"Position {index + 1} needs a title."
        if len(title) > MAX_TEXT:
            return None, f"The title of position {index + 1} is too long."
        if title.casefold() in {p["title"].casefold() for p in positions}:
            return None, f"Two positions are both called {title}. Give each a different title."
        if sizes[index] == 0:
            return None, f"Position {index + 1} ({title}) needs at least one candidate."
        position = {"title": title, "display_order": index + 1}
        screen_of.append(screen_of[-1] + (0 if (index + 1) in joined else 1) if screen_of else 1)
        choices = []
        for offset in range(sizes[index]):
            at = cursor + offset
            label = _clean(labels[at])
            if not label:
                return None, f"A candidate under position {index + 1} ({title}) has no name."
            if len(label) > MAX_TEXT:
                return None, f"A candidate name under position {index + 1} ({title}) is too long."
            path = (paths[at] or "").strip() or None
            digest = (digests[at] or "").strip() or None
            if label.casefold() in {c["label"].casefold() for c in choices}:
                return None, f"{title} lists {label} twice."
            choices.append({
                "label": label,
                "display_order": offset + 1,
                "image_path": path,
                "image_sha256": digest,
            })
        cursor += sizes[index]
        position["choices"] = choices
        positions.append(position)
    # A screen holding two or more positions is stored under its screen number; a lone position
    # gets no group, exactly as when no number was typed.
    members = {}
    for number in screen_of:
        members[number] = members.get(number, 0) + 1
    for position, number in zip(positions, screen_of):
        if members[number] > 1:
            position["group"] = number
    return positions, None
