"""Build scrubbed transcript messages without performing I/O."""
import hashlib

from .penny_scrub import scrub


def _tool_content(content: str) -> str:
    content = scrub(content)
    return content[:4000] + '… [cut]' if len(content) > 4000 else content


def turn_messages(user_content, assistant_content, messages, *, now_ms) -> list[dict]:
    """Capture the current turn, with tool entries between user and final reply.

    Hermes supplies normalized dictionaries and JSON-string function arguments.
    Only the transcript suffix after its last user row belongs to this turn.
    """
    rows = messages or []
    start = 0
    for index, row in enumerate(rows):
        if row.get('role') == 'user':
            start = index + 1
    captured = [{'role': 'user', 'content': scrub(user_content), 'timestamp': now_ms}]
    for row in rows[start:]:
        if row.get('role') == 'assistant':
            for call in row.get('tool_calls') or []:
                function = call.get('function') or {}
                content = f"{function.get('name', '')} {function.get('arguments', '')}"
                captured.append({'role': 'tool', 'content': _tool_content(content), 'timestamp': now_ms})
        elif row.get('role') == 'tool':
            captured.append({'role': 'tool', 'content': _tool_content(row.get('content') or ''),
                             'timestamp': now_ms})
    captured.append({'role': 'assistant', 'content': scrub(assistant_content), 'timestamp': now_ms})
    return captured


def delegation_message(task, result) -> dict:
    """Return one tagged message; the caller supplies its capture timestamp."""
    return {'role': 'tool', 'content': _tool_content(f'[delegation] task: {task}\nresult: {result}')}


def batch_id(root_session_id, turn_number) -> str:
    if len(root_session_id) > 90:
        root_session_id = hashlib.sha256(root_session_id.encode('utf-8')).hexdigest()[:32]
    identifier = f'{root_session_id}:{turn_number}'
    assert len(identifier) < 128, 'Batch id exceeds length limit'
    return identifier
