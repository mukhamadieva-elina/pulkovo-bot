"""Neutral marker for testing moderation behavior without offensive fixtures."""

import re

from pulkovo.protection import normalized


def synthetic_spans(text):
    value = normalized(text)
    return value, [match.span() for match in re.finditer(r'\bругательство\b', value)]
