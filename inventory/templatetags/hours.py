"""Ore lavorate in formato ore:minuti (i minuti sono come si salvano)."""
from django import template

register = template.Library()


@register.filter
def hm(minutes):
    """450 → «7:30»; 0 o niente → «0:00»."""
    try:
        minutes = int(minutes or 0)
    except (TypeError, ValueError):
        return ""
    return f"{minutes // 60}:{minutes % 60:02d}"
