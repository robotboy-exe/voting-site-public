"""T241: grouping of ballot positions into voter screens (presentation only).

Positions sharing a positive `group` appear together on one screen, placed at the lowest
`display_order` among its members; positions inside a screen keep `display_order`. Every
position without a group is its own screen. Partial grouping and no grouping are valid. The
group never affects what is stored, the ballot hash or what the voter submits.
"""


def build_screens(positions):
    """Return a list of screens, each a list of position dicts, in voter order."""
    ordered = sorted(
        positions or [],
        key=lambda p: (p.get("display_order") if p.get("display_order") is not None else 0,
                       str(p.get("id", ""))),
    )
    screens = []
    by_group = {}
    for position in ordered:
        group = position.get("group")
        if group is None:
            screens.append([position])
        elif group in by_group:
            by_group[group].append(position)
        else:
            by_group[group] = [position]
            screens.append(by_group[group])
    return screens


def first_incomplete_screen(screens, chosen):
    """1-based number of the first screen holding a contested position with no valid pick.

    `chosen` maps position id (str) to the position's chosen choice id (str, already known to
    be valid). A one-candidate position is complete by construction. Returns 1 when every
    screen is complete or there are no screens.
    """
    for number, screen in enumerate(screens, start=1):
        for position in screen:
            if not position.get("unopposed") and str(position.get("id")) not in chosen:
                return number
    return 1


def valid_selections(positions, submitted):
    """Subset of `submitted` ({position id: choice id}) naming a real choice of that position."""
    chosen = {}
    for position in positions or []:
        pid = str(position.get("id"))
        wanted = submitted.get(pid)
        if wanted is not None and any(str(c.get("id")) == wanted for c in position.get("choices", [])):
            chosen[pid] = wanted
    return chosen


def joins_from_positions(positions):
    """For positions in display order: True where a position shares the screen of the one above (T287).

    Only adjacent positions with the same group count as joined, so a saved ballot is shown to the
    editor exactly as its adjacent runs; non-adjacent sharing is reported by nonadjacent_groups.
    """
    joins = []
    for index, position in enumerate(positions or []):
        group = position.get("group")
        previous = positions[index - 1].get("group") if index else None
        joins.append(bool(index and group is not None and group == previous))
    return joins


def screen_numbers(joins):
    """1-based screen number of each position given its joined flags (the first never joins)."""
    numbers, current = [], 0
    for index, joined in enumerate(joins):
        if index == 0 or not joined:
            current += 1
        numbers.append(current)
    return numbers


def nonadjacent_groups(positions):
    """Sorted group values that appear in more than one separate run of positions."""
    seen, closed, bad = None, set(), set()
    for position in positions or []:
        group = position.get("group")
        if group != seen:
            if seen is not None:
                closed.add(seen)
            if group is not None and group in closed:
                bad.add(group)
            seen = group
    return sorted(bad)
