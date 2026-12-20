"""Build channel-attributed publication titles without changing stored drafts."""
from collections.abc import Mapping


def original_channel_name(metadata):
    """Prefer the channel display name, retaining uploader fallback for old metadata."""
    if not isinstance(metadata, Mapping):
        return ''
    for key in ('channel', 'uploader'):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return ' '.join(value.split())
    return ''


def format_upload_title(title, channel_name, max_length):
    """Reserve room for a closed attribution prefix and avoid duplicate prefixes."""
    title = ' '.join(str(title or '').split())
    channel = ' '.join(str(channel_name or '').split())
    limit = max(0, int(max_length))
    if not channel or not title:
        return title[:limit]
    full_prefix = f'【{channel}】'
    # Strip repeated copies too, so a saved/pasted publication title stays stable.
    while title.startswith(full_prefix):
        title = title[len(full_prefix):].lstrip()
    if limit < 4:
        return title[:limit]
    channel = channel[:limit - 3]  # Leave at least one character for the title.
    prefix = f'【{channel}】'
    # Also accept a previously shortened publication prefix on retry.
    while title.startswith(prefix):
        title = title[len(prefix):].lstrip()
    return prefix + title[:limit - len(prefix)]
