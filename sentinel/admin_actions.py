from django import template


register = template.Library()


@register.simple_tag
def bulk_action_buttons(choices):
    actions = [(value, label) for value, label in choices if value]
    if len(actions) <= 1:
        return actions, []
    primary = [action for action in actions if action[0] != "delete_selected"][:3]
    return primary, [action for action in actions if action not in primary]
