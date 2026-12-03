"""Template helpers for the admin changelist filter sidebar."""

import re

from django import template

register = template.Library()

# Django writes the "Show counts" number into the choice label itself, as "Title (12)"
_FACET_RE = re.compile(r"^(?P<label>.*) \((?P<count>\d+)\)$", re.DOTALL)


@register.filter
def split_facet(display):
    """Split "Title (12)" into ("Title", 12); a label with no trailing count gives (label, None)."""
    match = _FACET_RE.match(str(display))
    if match is None:
        return str(display), None
    return match.group("label"), int(match.group("count"))
