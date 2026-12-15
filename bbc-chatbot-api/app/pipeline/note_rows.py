"""The rows of a lead's notes written back as they are, one writer for every rewrite of the notes: the contact order
(callback_intent), the lines of who flies each leg (leg_groups), and the service's "Chat:" line, leg ranges and written
lines (lead_service). Each reads the notes with str.splitlines() and writes them back here, so a rewrite after another
reads the rows the first one kept (CodeRabbit #321, round 48)."""


def rows_text(rows: list[str]) -> str:
    """The notes' rows joined as they are, a person's indentation and blank rows at either end kept; "" when no row
    holds anything. A blank row at the end is written with the line break str.splitlines() needs to read it again:
    joined alone, " Called twice." and "" gave " Called twice.\\n", which reads back as the one row, and the next
    rewrite lost the blank row (CodeRabbit #321, round 48). A strip() of the whole took the blank rows at the ends and
    the first row's indentation with the line it was there to place (CodeRabbit #321, round 47)."""
    if not any(r.strip() for r in rows):
        return ""
    text = "\n".join(rows)
    return text + "\n" if rows[-1] == "" else text
