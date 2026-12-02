"""Template helper that hands the Job changelist toolbar the values of its date range."""

from django import template

register = template.Library()


@register.simple_tag
def date_range_values(cl):
    """The Start and End currently applied by the "Active between" filter, "" for the one left empty.

    The filter itself (`JobActiveBetweenFilter`) is what reads the two parameters and narrows the
    queryset, so this asks the changelist for it. It is found by the parameter names it carries
    rather than by class, so this module does not need to import the admin.
    """
    for spec in cl.filter_specs:
        if getattr(spec, "PARAM_FROM", None):
            used = spec.used_parameters
            return {"start": used.get(spec.PARAM_FROM, ""), "end": used.get(spec.PARAM_TO, "")}
    return {"start": "", "end": ""}
