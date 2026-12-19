"""Shared room selection for the MCP server, scheduler and watcher."""


def split_rooms(text):
    return text.replace(",", " ").split()


def matches(query, rooms):
    """Exact IDs outrank partial names across all candidate accounts."""
    q = str(query).strip()
    exact, partial = [], []
    for row in rooms:
        if q == row[0]:
            exact.append(row)
        elif q and q.lower() in row[1].lower():
            partial.append(row)
    return exact or partial


def any_matches(session, query):
    # A readable ID may not yet appear in the full room list.
    q = str(query).strip()
    for r in session.readable_rooms():
        if r["room_id"] == q:
            return [(q, r["name"])]
    return matches(q, ((str(cid), session.room_name(cid)) for cid in session.rooms()))
